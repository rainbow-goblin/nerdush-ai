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
from nerdush.tool_runtime import collector_source_enabled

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
            "compare",
            "evidence",
            "fleet_evidence",
            "monitoring_overview",
            "group",
        ],
        targets: str | list[str] = "",
        query: str = "",
        fields: str = "",
        selector: str = "",
        limit: int = 500,
        offset: int = 0,
    ) -> str:
        """Read live monitoring evidence for named targets or the monitored fleet.

        Use evidence or compare with registered Checkmk paths, fleet_evidence
        for symmetric live evidence, monitoring_overview for fleet counts,
        and group for one allowed monitoring selector. Graph queries and
        inventory selection belong to query_topology2.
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
            "selector": selector,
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
                if selector:
                    return {"error": "use_query_topology2_for_asset_selection"}
                if not collector_source_enabled("checkmk"):
                    return {"error": "collector_source_disabled", "source_class": "checkmk"}
                snapshot = await topology.inventory_snapshot()
                names = sorted({str(row["name"]) for row in snapshot.get("hosts", [])
                                if isinstance(row, dict) and row.get("name")})
                if target_text:
                    requested = {item.strip() for item in target_text.split(",") if item.strip()}
                    names = [name for name in names if name in requested]
                requested_targets = names[bounded_offset:bounded_offset + bounded_limit]
                inventory = {"available_hosts": len(names), "coverage": {
                    "complete": bounded_offset == 0 and len(names) <= bounded_limit}}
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
