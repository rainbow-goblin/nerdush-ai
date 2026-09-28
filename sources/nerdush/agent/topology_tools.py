"""The thirteen topology and hardware-inventory collector tools.

All thirteen are internal-only (see INTERNAL_RUNTIME_TOOL_NAMES in
agent/tools.py and tests/test_agent_tool_visibility.py, the safety net this
split must keep passing): the model never picks any of them directly, only
inspect_infrastructure/query_infrastructure/explore_topology do, by name.

All thirteen depend only on topology_repository -- the largest single-service
cluster, sharing one guard (`if topology_repository is not None:`) in the
original. Unlike Junos/Linux/pfSense/Check_MK, none of these pass
tool_cache.enabled/live_freshness_seconds through to execute_tool (except
get_host_details, which explicitly disables caching): they rely on
execute_tool's own defaults. That is original behavior, preserved as-is, not
something this move normalizes to match the other clusters.

Fifth cluster moved out of build_agent_tools. Every function body is a
verbatim move, diffed line for line against the original.
"""

from __future__ import annotations

from typing import Literal

from langchain_core.tools import tool

from nerdush.config import ToolLoggingSettings, ToolResultEncoding
from nerdush.topology import TopologyRepository

from .tool_execution import execute_tool


# Register topology tools.
# The public tool closures are bound here; calls cross the shared execution boundary for
# cache, evidence, and logging behavior.
def register_topology_tools(
    topology_repository: TopologyRepository,
    *,
    tool_logging: ToolLoggingSettings,
    tool_result_encoding: ToolResultEncoding,
) -> list:
    @tool
    async def resolve_host_identity(query: str, from_text: bool = False) -> str:
        """Resolve one explicit host identity to its canonical topology asset. query may be an exact inventory or Check_MK name, internal hostname, DNS name, non-loopback IPv4 address (with optional CIDR prefix), or MAC address. The result publishes separate Check_MK, inventory and address locators; absence from monitoring does not invalidate the host. Ambiguous or absent names are returned with candidates or a useful not-found result. Use this before any single-host tool when the user did not provide an exact canonical name."""
        arguments = {"query": query, "from_text": bool(from_text)}
        return await execute_tool(
            "resolve_host_identity",
            arguments,
            lambda: (
                topology_repository.resolve_host_identity_from_text(query)
                if from_text
                else topology_repository.resolve_host_identity(query)
            ),
            tool_logging,
            tool_result_encoding,
        )

    @tool
    async def get_topology_asset(query: str) -> str:
        """Resolve one host, configured network, service, interface or external asset from the current topology. Host results use the normalized compact summary and advertise public facade/data-path access instead of embedding large raw inventories or internal collectors. Use exact names, aliases, IP addresses, network IDs, CIDRs or canonical IDs. Returns no result when the name is ambiguous."""
        arguments = {"query": query}
        return await execute_tool(
            "get_topology_asset",
            arguments,
            lambda: topology_repository.resolve_asset_compact(query),
            tool_logging,
            tool_result_encoding,
        )

    @tool
    async def search_topology_assets(
        query: str, node_type: str = "", limit: int = 20
    ) -> str:
        """Search the compiled infrastructure topology by name, alias, IP, CIDR or ID. Host matches use the normalized compact summary. node_type may be host, network, service, interface, external, group or storage_endpoint."""
        bounded = max(1, min(int(limit), 100))
        arguments = {"query": query, "node_type": node_type, "limit": bounded}
        types = [node_type] if node_type else []
        return await execute_tool(
            "search_topology_assets",
            arguments,
            lambda: topology_repository.search_compact(
                query, node_types=types, limit=bounded
            ),
            tool_logging,
            tool_result_encoding,
        )

    @tool
    async def get_topology_subgraph(
        asset: str,
        depth: int = 1,
        relations: str = "",
    ) -> str:
        """Get a bounded compact neighborhood around one topology asset. Host nodes contain summaries and public facade/data-path metadata, not raw interface or LLDP arrays. relations is an optional comma-separated allow-list. LLDP connected_to and Check_MK reachability_parent are structural, not causal evidence."""
        bounded_depth = max(1, min(int(depth), 3))
        arguments = {"asset": asset, "depth": bounded_depth, "relations": relations}

        # Produce operation for the agent's evidence workflow.
        async def operation() -> object:
            node = await topology_repository.resolve_asset(asset)
            if not node:
                return {"error": "asset_not_found_or_ambiguous", "query": asset}
            allowed = [item.strip() for item in relations.split(",") if item.strip()]
            return await topology_repository.get_subgraph_compact(
                str(node["id"]), depth=bounded_depth, relations=allowed
            )

        return await execute_tool(
            "get_topology_subgraph",
            arguments,
            operation,
            tool_logging,
            tool_result_encoding,
        )

    @tool
    async def get_topology_blast_radius(asset: str, depth: int = 3) -> str:
        """Get reverse causal dependents for an asset. Traverses only explicit causal relations; Check_MK parents and LLDP links are deliberately excluded."""
        bounded_depth = max(1, min(int(depth), 3))
        arguments = {"asset": asset, "depth": bounded_depth}

        # Produce operation for the agent's evidence workflow.
        async def operation() -> object:
            node = await topology_repository.resolve_asset(asset)
            if not node:
                return {"error": "asset_not_found_or_ambiguous", "query": asset}
            return await topology_repository.get_blast_radius_compact(
                str(node["id"]), depth=bounded_depth
            )

        return await execute_tool(
            "get_topology_blast_radius",
            arguments,
            operation,
            tool_logging,
            tool_result_encoding,
        )

    @tool
    async def get_unaccounted_hosts(limit: int = 100) -> str:
        """Return counts of unresolved collector observations retained in source-scoped raw storage. These observations are deliberately not canonical hosts and never enter host identity resolution."""
        bounded = max(1, min(int(limit), 500))
        arguments = {"limit": bounded}
        return await execute_tool(
            "get_unaccounted_hosts",
            arguments,
            topology_repository.get_unresolved_observation_summary,
            tool_logging,
            tool_result_encoding,
        )

    @tool
    async def list_hardware_inventory(limit: int = 500) -> str:
        """List hosts whose complete sanitized hardware facts were retained from the latest full discovery, including source, timestamp and fact count. Use this to measure hardware coverage before making network-wide inventory claims."""
        bounded = max(1, min(int(limit), 500))
        arguments = {"limit": bounded}
        return await execute_tool(
            "list_hardware_inventory",
            arguments,
            lambda: topology_repository.list_hardware_inventory(bounded),
            tool_logging,
            tool_result_encoding,
        )

    @tool
    async def get_hardware_inventory(
        host: str,
        section: Literal[
            "summary",
            "identity",
            "cpu",
            "memory",
            "storage",
            "network",
            "os",
            "virtualization",
            "all",
        ] = "summary",
        fact: str = "",
    ) -> str:
        """Read hardware facts retained by the latest full discovery for one exact host. Sections provide focused access; section=all returns the complete sanitized Ansible setup or NETCONF payload and may be large. Set fact to one exact Ansible fact key for efficient arbitrary field access. This is stored discovery evidence, not a new connection to the host."""
        arguments = {"host": host, "section": section, "fact": fact}
        return await execute_tool(
            "get_hardware_inventory",
            arguments,
            lambda: topology_repository.get_hardware_inventory(
                host, section=section, fact=fact
            ),
            tool_logging,
            tool_result_encoding,
        )

    @tool
    async def query_hardware_inventory(
        paths: str,
        hosts: str = "",
        offset: int = 0,
        limit: int = 50,
    ) -> str:
        """Select identical hardware facts across multiple hosts or the entire infrastructure. Use this for comparative/list questions when the desired fields are known, such as every server model, CPU count, RAM size, disk model/serial, or NIC attributes. paths is a comma-separated list of Ansible fact paths and supports * wildcards, for example: ansible_product_*, ansible_processor_*, ansible_devices.*.model, ansible_devices.*.serial. hosts is an optional comma-separated list of exact host names; leave it empty for all inventoried hosts. Results are paginated with offset/limit; follow next_offset until null when the user requests all infrastructure. Do not use this to locate an unknown value such as an arbitrary MAC—use search_infrastructure_inventory instead."""
        bounded_offset = max(0, int(offset))
        bounded_limit = max(1, min(int(limit), 500))
        arguments = {
            "paths": paths,
            "hosts": hosts,
            "offset": bounded_offset,
            "limit": bounded_limit,
        }
        return await execute_tool(
            "query_hardware_inventory",
            arguments,
            lambda: topology_repository.query_hardware_inventory(**arguments),
            tool_logging,
            tool_result_encoding,
        )

    @tool
    async def search_infrastructure_inventory(
        query: str,
        host: str = "",
        include_hardware: bool = True,
        include_topology: bool = True,
        limit: int = 100,
    ) -> str:
        """Find an unknown value or identifier anywhere in retained hardware facts and canonical topology. Use this for MAC addresses, IP addresses, serial numbers, WWN, disk models, NIC names, PCI identifiers, host aliases, interface descriptions, or any text when the fact path is not known. MAC matching ignores common separators. host optionally restricts the search to one exact host and its topology interfaces. Returned matches include source, asset/host, exact path and scalar value. Increase limit only when necessary; if truncated=true, narrow the query or host. For known fields across many hosts use query_hardware_inventory instead."""
        bounded_limit = max(1, min(int(limit), 500))
        arguments = {
            "query": query,
            "host": host,
            "include_hardware": include_hardware,
            "include_topology": include_topology,
            "limit": bounded_limit,
        }
        return await execute_tool(
            "search_infrastructure_inventory",
            arguments,
            lambda: topology_repository.search_infrastructure_inventory(**arguments),
            tool_logging,
            tool_result_encoding,
        )

    @tool
    async def get_network_inventory(
        hosts: str = "",
        include_dependencies: bool = False,
        offset: int = 0,
        limit: int = 500,
        view: Literal["summary", "details"] = "summary",
        fields: str = "",
        selector: str = "",
    ) -> str:
        """Return an inventory view with explicit coverage.

        The default summary covers every selected canonical host using only
        canonical name, primary IP, OS, asset kind, virtualization and
        monitoring fields. It is the correct tool for requests such as
        "show servers", "full server list" or "one host per line with IP".
        The fields parameter is only for extra fields, e.g. addresses for all
        verified IPs. Use details only for a bounded
        host set when raw NIC, route, DNS and topology facts are required.
        Details are cursor-paginated; summary pagination is used only when
        more than 500 selected hosts exist. Dependencies are off by default
        because they are orthogonal to a server list.
        """
        bounded_offset = max(0, int(offset))
        bounded_limit = max(1, min(int(limit), 500))
        arguments = {
            "hosts": hosts,
            "include_dependencies": include_dependencies,
            "offset": bounded_offset,
            "limit": bounded_limit,
            "view": view,
        }
        if fields:
            arguments["fields"] = fields
        if selector:
            arguments["selector"] = selector
        return await execute_tool(
            "get_network_inventory",
            arguments,
            lambda: topology_repository.get_network_inventory(**arguments),
            tool_logging,
            tool_result_encoding,
        )

    @tool
    async def get_host_details(
        host: str,
        section: Literal[
            "system",
            "hardware",
            "interfaces",
            "storage",
            "services",
            "processes",
            "events",
        ],
    ) -> str:
        """Reserved read-only detail provider for Linux, Windows, FreeBSD and otherwise unsupported hosts. This is intentionally a typed placeholder: it returns a not_implemented reminder until a cached platform collector is added. Junos compact summaries point to the existing get_junos_* tools instead."""
        arguments = {"host": host, "section": section}

        # Produce operation for the agent's evidence workflow.
        async def operation() -> object:
            node = await topology_repository.resolve_asset_compact(host)
            if not node or node.get("type") != "host":
                return {
                    "status": "not_found",
                    "host": host,
                    "section": section,
                }
            family = str(node.get("platform", {}).get("family") or "unknown")
            return {
                "status": "not_implemented",
                "tool": "get_host_details",
                "host": node.get("name"),
                "platform_family": family,
                "section": section,
                "message": (
                    "Reserved bookmark only: implement the cached read-only "
                    f"{family} provider for section '{section}'."
                ),
            }

        return await execute_tool(
            "get_host_details",
            arguments,
            operation,
            tool_logging,
            tool_result_encoding,
            cache_enabled=False,
        )

    @tool
    async def get_topology_changes(offset: int = 0, limit: int = 100) -> str:
        """Compare current and previous canonical topology generations. Results are category-counted and cursor-paginated; follow next_offset only when record-level changes are required."""
        bounded_offset = max(0, int(offset))
        bounded_limit = max(1, min(int(limit), 500))
        return await execute_tool(
            "get_topology_changes",
            {"offset": bounded_offset, "limit": bounded_limit},
            lambda: topology_repository.diff_previous_compact(
                offset=bounded_offset, limit=bounded_limit
            ),
            tool_logging,
            tool_result_encoding,
        )

    return [
        resolve_host_identity,
        get_topology_asset,
        search_topology_assets,
        get_topology_subgraph,
        get_topology_blast_radius,
        get_unaccounted_hosts,
        get_topology_changes,
        get_host_details,
        list_hardware_inventory,
        get_hardware_inventory,
        query_hardware_inventory,
        search_infrastructure_inventory,
        get_network_inventory,
    ]
