"""The query_infrastructure tool -- one of the eight tools the model can
actually choose (see INTERNAL_RUNTIME_TOOL_NAMES in agent/tools.py and
tests/test_agent_tool_visibility.py, the safety net this split must keep
passing).

Sixth of the eight model-visible tools moved out of build_agent_tools. This
one owns its own small evidence-registry setup (PathRegistry,
EvidenceResolver, and the _fetch_projection_source callback that bridges the
registry to get_host_context by name) -- nothing else in the file used any
of the three, so they move together with the tool as one self-contained
unit rather than becoming a separate shared prerequisite.

Verbatim move, diffed line for line against the original.
"""

from __future__ import annotations

from typing import Any, Literal

from langchain_core.tools import tool

from nerdush.checkmk import TopologyService
from nerdush.config import ToolLoggingSettings, ToolResultEncoding
from nerdush.evidence import EvidenceRef, EvidenceResolver, PathRegistry, SourceResult

from .tool_execution import execute_tool, invoke_internal_tool


def register_infrastructure_query_tools(
    topology: TopologyService,
    internal_tools: dict[str, Any],
    *,
    tool_logging: ToolLoggingSettings,
    tool_result_encoding: ToolResultEncoding,
) -> list:
    registry = PathRegistry()

    async def _fetch_projection_source(
        source: str,
        section: str,
        target: str,
    ) -> SourceResult:
        if (source, section) != ("checkmk_livestatus", "host_services"):
            return SourceResult(
                source=source,
                section=section,
                error="source_not_available",
            )
        outcome = await invoke_internal_tool(
            internal_tools, "get_host_context", {"host": target}
        )
        evidence = outcome.get("evidence")
        provenance: tuple[EvidenceRef, ...] = ()
        if isinstance(evidence, dict) and evidence.get("evidence_id"):
            provenance = (
                EvidenceRef(
                    evidence_id=str(evidence["evidence_id"]),
                    source=str(evidence.get("source") or source),
                    observed_at=str(evidence.get("observed_at") or ""),
                    payload_hash=str(evidence.get("payload_hash") or ""),
                ),
            )
        payload = outcome.get("result")
        source_error = str(outcome.get("error") or "")
        if not source_error and isinstance(payload, dict) and payload.get("error"):
            source_error = str(payload["error"])
        return SourceResult(
            source=source,
            section=section,
            payload=payload,
            provenance=provenance,
            error=source_error,
        )

    evidence_resolver = EvidenceResolver(
        _fetch_projection_source,
        registry=registry,
    )

    @tool
    async def query_infrastructure(
        operation: Literal[
            "list",
            "search",
            "fields",
            "compare",
            "evidence",
            "fleet_evidence",
            "changes",
            "monitoring_overview",
            "group",
        ],
        targets: str | list[str] = "",
        query: str = "",
        fields: str = "",
        view: Literal["summary", "details"] = "summary",
        include_dependencies: bool = False,
        limit: int = 500,
        offset: int = 0,
    ) -> str:
        """Query, filter or compare retained infrastructure data across sources.

        Use list for complete compact asset coverage, search for an unknown
        identifier such as an IP/MAC/serial, fields for allow-listed fact-path
        selection, compare for retained facts across named targets, evidence for
        registered live Check_MK paths across named targets, fleet_evidence for
        the same symmetric paths across every monitored canonical host, changes for topology
        generations, monitoring_overview for live fleet counts, and group for one
        allow-listed monitoring selector supplied in query.
        Results are bounded and always include coverage/truncation information.
        """
        target_text = (
            ",".join(str(item).strip() for item in targets if str(item).strip())
            if isinstance(targets, list)
            else str(targets)
        )
        bounded_limit = max(1, min(int(limit), 500))
        bounded_offset = max(0, int(offset))
        arguments = {
            "operation": operation,
            "targets": target_text,
            "query": query,
            "fields": fields,
            "view": view,
            "include_dependencies": include_dependencies,
            "limit": bounded_limit,
            "offset": bounded_offset,
        }

        async def operation_impl() -> object:
            if operation == "fleet_evidence":
                requested_paths = [
                    item.strip() for item in str(fields).split(",") if item.strip()
                ] or ["checkmk.host.state", "checkmk.resources.summary"]
                inventory_outcome = await invoke_internal_tool(
                    internal_tools,
                    "get_network_inventory",
                    {
                        "hosts": target_text,
                        "view": "summary",
                        "include_dependencies": False,
                        "limit": bounded_limit,
                        "offset": bounded_offset,
                    },
                )
                inventory = inventory_outcome.get("result")
                if not isinstance(inventory, dict) or inventory.get("error"):
                    return {
                        "error": "fleet_inventory_unavailable",
                        "source": inventory_outcome,
                    }
                inventory_hosts = inventory.get("hosts")
                if (
                    isinstance(inventory_hosts, dict)
                    and inventory_hosts.get("format") == "table-v1"
                ):
                    columns = [str(item) for item in inventory_hosts.get("columns", [])]
                    inventory_hosts = [
                        dict(zip(columns, row, strict=False))
                        for row in inventory_hosts.get("rows", [])
                        if isinstance(row, list)
                    ]
                if not isinstance(inventory_hosts, list):
                    inventory_hosts = []
                requested_targets = sorted(
                    {
                        str(item.get("canonical_host") or "").strip()
                        for item in inventory_hosts
                        if isinstance(item, dict)
                        and item.get("monitoring") == "checkmk"
                        and str(item.get("canonical_host") or "").strip()
                    }
                )
                try:
                    result = (
                        await evidence_resolver.resolve(
                            requested_paths,
                            requested_targets,
                        )
                    ).as_dict()
                except ValueError as exc:
                    return {
                        "error": "invalid_evidence_request",
                        "detail": str(exc),
                        "registry_version": registry.VERSION,
                        "supported_paths": registry.describe(),
                    }
                result["fleet_coverage"] = {
                    "inventory_complete": bool(
                        isinstance(inventory.get("coverage"), dict)
                        and inventory["coverage"].get("complete")
                    ),
                    "inventory_hosts": int(inventory.get("available_hosts", 0)),
                    "monitored_hosts": len(requested_targets),
                    "returned_hosts": len(result.get("records", {})),
                    "offset": bounded_offset,
                    "limit": bounded_limit,
                }
                return result
            if operation in {"evidence", "compare"}:
                requested_paths = [
                    item.strip() for item in str(fields).split(",") if item.strip()
                ]
                use_projection = operation == "evidence" or any(
                    path.startswith("checkmk.") for path in requested_paths
                )
                if use_projection:
                    requested_targets = [
                        item.strip() for item in target_text.split(",") if item.strip()
                    ]
                    try:
                        projection = await evidence_resolver.resolve(
                            requested_paths,
                            requested_targets,
                        )
                    except ValueError as exc:
                        return {
                            "error": "invalid_evidence_request",
                            "detail": str(exc),
                            "registry_version": registry.VERSION,
                            "supported_paths": registry.describe(),
                        }
                    return projection.as_dict()
            if operation == "list":
                return await invoke_internal_tool(
                    internal_tools,
                    "get_network_inventory",
                    {
                        "hosts": target_text,
                        "view": view,
                        "include_dependencies": include_dependencies,
                        "limit": bounded_limit,
                        "offset": bounded_offset,
                    },
                )
            if operation == "search":
                if not str(query).strip():
                    return {"error": "search_query_required"}
                return await invoke_internal_tool(
                    internal_tools,
                    "search_infrastructure_inventory",
                    {
                        "query": query,
                        "host": target_text,
                        "include_hardware": True,
                        "include_topology": True,
                        "limit": bounded_limit,
                    },
                )
            if operation in {"fields", "compare"}:
                if not str(fields).strip():
                    return {"error": "field_paths_required"}
                return await invoke_internal_tool(
                    internal_tools,
                    "query_hardware_inventory",
                    {
                        "paths": fields,
                        "hosts": target_text,
                        "limit": bounded_limit,
                        "offset": bounded_offset,
                    },
                )
            if operation == "changes":
                return await invoke_internal_tool(
                    internal_tools, "get_topology_changes", {}
                )
            if operation == "monitoring_overview":
                return await invoke_internal_tool(
                    internal_tools, "get_monitoring_summary", {}
                )
            if operation == "group":
                return await topology.group_hosts_by_monitoring_selector(query)
            return {"error": "unsupported_query_operation"}

        return await execute_tool(
            "query_infrastructure",
            arguments,
            operation_impl,
            tool_logging,
            tool_result_encoding,
        )

    return [query_infrastructure]
