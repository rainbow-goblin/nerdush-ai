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

import asyncio
from typing import Any, Literal

from langchain_core.tools import tool

from nerdush.checkmk import TopologyService
from nerdush.config import ToolLoggingSettings, ToolResultEncoding
from nerdush.evidence import EvidenceRef, EvidenceResolver, PathRegistry, SourceResult
from nerdush.tool_runtime import collector_source_enabled

from .semantic_projection import project_fact_paths
from .tool_execution import execute_tool, invoke_internal_tool


# Register infrastructure query tools.
# The public tool closures are bound here; calls cross the shared execution boundary for
# cache, evidence, and logging behavior.
def register_infrastructure_query_tools(
    topology: TopologyService,
    internal_tools: dict[str, Any],
    *,
    tool_logging: ToolLoggingSettings,
    tool_result_encoding: ToolResultEncoding,
) -> list:
    registry = PathRegistry()

    # Fetch projection source.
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
        source: Literal["all", "monitoring", "inventory"] = "all",
        selector: str = "",
        view: Literal["summary", "details"] = "summary",
        include_dependencies: bool = False,
        limit: int = 500,
        offset: int = 0,
    ) -> str:
        """Query, filter or compare retained infrastructure data across sources.

        Use list for compact asset coverage. Its default summary ALREADY includes
        canonical_host and primary_ip. For every host and IP, call list with
        view=summary, no fields and no selector; never request details for this.
        Optional fields may request addresses (all verified IPs), model, vendor,
        memory_mb, processor_vcpus or storage_devices. Search covers both
        Check_MK hosts/services (including OK checks, output and check command)
        and retained inventory/topology by default. Set source=monitoring to
        search Check_MK only, or source=inventory for identifiers such as
        IP/MAC/serial. An absent service from Check_MK does not prove it is not
        configured on a host. Use fields for allow-listed fact-path
        selection, compare for retained facts across named targets, evidence for
        registered live Check_MK paths across named targets, fleet_evidence for
        the same symmetric paths across every monitored canonical host, changes for topology
        generations, monitoring_overview for live fleet counts, and group for one
        allow-listed monitoring selector supplied in query.
        Results are bounded and always include coverage/truncation information.
        For list, fields or fleet_evidence, selector accepts semicolon-separated
        network:NET52, group:group-name, platform:linux, exclude:host1,host2.
        Network membership is taken from the configured topology graph.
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
            "source": source,
            "selector": selector,
            "view": view,
            "include_dependencies": include_dependencies,
            "limit": bounded_limit,
            "offset": bounded_offset,
        }

        # Produce operation impl for the agent's evidence workflow.
        # The tool translates validated arguments into read-only collector calls and
        # returns a structured evidence result.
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
                        **({"selector": selector} if selector else {}),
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
                if not requested_targets:
                    return {
                        "schema": "nerdush-evidence-projection/v1",
                        "targets": [],
                        "paths": requested_paths,
                        "records": {},
                        "coverage": {
                            "complete": bool(inventory.get("coverage", {}).get("complete")),
                            "expected_leaves": 0,
                            "returned_leaves": 0,
                            "symmetric": True,
                        },
                        "fleet_coverage": {
                            "inventory_hosts": inventory.get("available_hosts", 0),
                            "monitored_hosts": 0,
                            "offset": bounded_offset,
                            "limit": bounded_limit,
                        },
                    }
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
                if view == "details" and not target_text and not selector:
                    return {
                        "error": "unbounded_inventory_details_request",
                        "guidance": (
                            "For the complete host/IP list use operation=list, "
                            "view=summary. If raw network facts for every host "
                            "are specifically needed, call get_network_inventory "
                            "with view=details and follow next_offset until null."
                        ),
                    }
                return await invoke_internal_tool(
                    internal_tools,
                    "get_network_inventory",
                    {
                        "hosts": target_text,
                        "view": view,
                        "include_dependencies": include_dependencies,
                        **({"fields": fields} if fields else {}),
                        **({"selector": selector} if selector else {}),
                        "limit": bounded_limit,
                        "offset": bounded_offset,
                    },
                )
            if operation == "search":
                if not str(query).strip():
                    return {"error": "search_query_required"}
                inventory_call = (
                    "search_infrastructure_inventory",
                    {
                        "query": query,
                        "host": target_text,
                        "include_hardware": True,
                        "include_topology": True,
                        "limit": bounded_limit,
                    },
                )
                monitoring_call = (
                    "find_monitored_objects",
                    {"query": query, "limit": min(bounded_limit, 50)},
                )
                selected = {
                    "all": (monitoring_call, inventory_call),
                    "monitoring": (monitoring_call,),
                    "inventory": (inventory_call,),
                }[source]
                outcomes = await asyncio.gather(
                    *(
                        invoke_internal_tool(internal_tools, name, args)
                        for name, args in selected
                    )
                )
                if len(outcomes) == 1:
                    return outcomes[0]
                return {
                    "query": query,
                    "sources": {
                        name: outcome for (name, _), outcome in zip(selected, outcomes)
                    },
                    "coverage": {
                        "searched": [name for name, _ in selected],
                        "failed": [
                            name
                            for (name, _), outcome in zip(selected, outcomes)
                            if outcome.get("error")
                            or (
                                isinstance(outcome.get("result"), dict)
                                and outcome["result"].get("error")
                            )
                        ],
                    },
                }
            if operation in {"fields", "compare"}:
                if not str(fields).strip():
                    return {"error": "field_paths_required"}
                if selector:
                    selected = await invoke_internal_tool(
                        internal_tools,
                        "get_network_inventory",
                        {
                            "hosts": target_text,
                            "view": "summary",
                            "selector": selector,
                            "limit": bounded_limit,
                            "offset": bounded_offset,
                        },
                    )
                    inventory = selected.get("result")
                    if not isinstance(inventory, dict) or inventory.get("error"):
                        return {
                            "error": "asset_selection_failed",
                            "selection": selected,
                        }
                    rows = inventory.get("hosts", [])
                    if isinstance(rows, dict) and rows.get("format") == "table-v1":
                        columns = [str(name) for name in rows.get("columns", [])]
                        rows = [
                            dict(zip(columns, row, strict=False))
                            for row in rows.get("rows", []) if isinstance(row, list)
                        ]
                    names = [
                        str(row.get("canonical_host")) for row in rows
                        if isinstance(row, dict) and row.get("canonical_host")
                    ]
                    if not names:
                        return {
                            "results": [],
                            "selection": inventory,
                            "coverage": inventory.get("coverage", {}),
                        }
                    facts = await invoke_internal_tool(
                        internal_tools,
                        "query_hardware_inventory",
                        {
                            "paths": fields,
                            "hosts": ",".join(names),
                            "limit": len(names),
                            "offset": 0,
                        },
                    )
                    facts_result = facts.get("result")
                    fact_rows = facts_result.get("results", []) if isinstance(facts_result, dict) else []
                    if isinstance(fact_rows, dict) and fact_rows.get("format") == "table-v1":
                        columns = [str(name) for name in fact_rows.get("columns", [])]
                        fact_rows = [
                            dict(zip(columns, row, strict=False))
                            for row in fact_rows.get("rows", []) if isinstance(row, list)
                        ]
                    facts_coverage = (
                        isinstance(facts_result, dict)
                        and facts_result.get("count") == len(names)
                        and not facts_result.get("selection_errors")
                        and isinstance(fact_rows, list)
                        and len(fact_rows) == len(names)
                        and all(
                            isinstance(row, dict) and bool(row.get("values"))
                            for row in fact_rows
                        )
                    )
                    return {
                        "selection": {
                            "selector": selector,
                            "available_hosts": inventory.get("available_hosts"),
                            "next_offset": inventory.get("next_offset"),
                            "selection_errors": inventory.get("selection_errors", []),
                        },
                        "facts": project_fact_paths(
                            facts_result if isinstance(facts_result, dict) else {},
                            paths=fields,
                            provenance=facts.get("evidence", {}),
                        ),
                        "coverage": {
                            "complete": bool(inventory.get("coverage", {}).get("complete"))
                            and not bool(inventory.get("selection_errors"))
                            and bool(facts_coverage)
                            and not facts.get("error")
                            and not (
                                isinstance(facts.get("result"), dict)
                                and facts["result"].get("error")
                            ),
                            "selected_hosts": len(names),
                        },
                    }
                facts = await invoke_internal_tool(
                    internal_tools,
                    "query_hardware_inventory",
                    {
                        "paths": fields,
                        "hosts": target_text,
                        "limit": bounded_limit,
                        "offset": bounded_offset,
                    },
                )
                result = facts.get("result")
                if not isinstance(result, dict) or result.get("error"):
                    return {"error": "hardware_facts_unavailable", "detail": result.get("error") if isinstance(result, dict) else facts.get("error")}
                return project_fact_paths(
                    result, paths=fields, provenance=facts.get("evidence", {}),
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
                if not collector_source_enabled("checkmk"):
                    return {
                        "error": "collector_source_disabled",
                        "source_class": "checkmk",
                    }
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
