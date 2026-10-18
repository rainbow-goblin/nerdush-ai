"""Expose DNS through the shared argument, execution and retained-result boundary."""
from langchain_core.tools import StructuredTool

from nerdush.dns_resolution import retained_report
from .tool_execution import execute_tool
from .topology2_tool import graph_scope


def register_dns_tool(resolver, graph, *, standard, declaration, tool_logging):
    async def resolve_dns(**supplied):
        values = standard.resolve_call("resolve_dns", supplied)
        async def operation():
            try:
                resolved = await resolver.resolve(**values)
            except ValueError as exc:
                return standard.normalize_result({"source": "dns", "rows": [], "error": str(exc),
                    "execution_status": "failed", "query_complete": False,
                    "issues": [{"source": "dns", "code": str(exc), "stage": "resolve"}]})
            return graph.retain_report(retained_report(resolved), scope=graph_scope())
        return await execute_tool("resolve_dns", values, operation, tool_logging,
            standard.document["model_delivery"]["encoding"], cache_enabled=False,
            result_normalizer=standard.normalize_result)
    return StructuredTool.from_function(name="resolve_dns", coroutine=resolve_dns,
        args_schema=standard.tool_arguments("resolve_dns", declaration),
        description=declaration.tools["resolve_dns"].description +
            (" Runtime address policy: ipv6=false; default forward queries use A only. "
             "AAAA and IPv6 reverse lookups are disabled." if not resolver.ipv6 else ""))
