"""Register infrastructure exchange using the common YAML argument standard."""

from __future__ import annotations

from langchain_core.tools import StructuredTool

from nerdush.config import ToolCacheSettings
from nerdush.infrastructure_query.declaration import InfrastructureDeclaration
from nerdush.standards import InterfaceStandard
from nerdush.topology2.cypher_graph import GraphSchema

from .tool_execution import execute_tool
from .topology2_tool import graph_scope


def register_infrastructure_tool(
    service, *, tool_logging, tool_result_encoding,
    standard: InterfaceStandard, declaration: InfrastructureDeclaration,
    tool_cache: ToolCacheSettings | None = None,
):
    """Expose one shared data service, keeping schema declarations out of Python."""
    arguments = standard.tool_arguments("query_infrastructure", declaration)

    async def query_infrastructure(**supplied) -> str:
        """Apply the declared schema before crossing the common execution boundary."""
        values = standard.resolve_call("query_infrastructure", supplied)
        return await execute_tool(
            "query_infrastructure", values,
            lambda: service.query(values["query"], parameters=values["parameters"],
                                  freshness=values["freshness"], scope=graph_scope()),
            # The declared exchange keeps arrays as arrays; generic table
            # compression belongs to tools without this structural standard.
            tool_logging, standard.document["model_delivery"]["encoding"],
            cache_policy=tool_cache, cache_return_reference=False,
            result_normalizer=standard.normalize_result,
        )

    catalogue = ""
    if service is not None and getattr(service, "graph", None) is not None:
        catalogue = "\n\n" + GraphSchema(service.graph.schema).catalogue()
        catalogue += "\nINSTALLED COLLECTOR COLLECTIONS: " + ", ".join(sorted({name for adapter in service.adapters.values()
            for name in getattr(adapter, "collections", {})}))
    return StructuredTool.from_function(
        name="query_infrastructure", coroutine=query_infrastructure,
        args_schema=arguments,
        description=declaration.tools["query_infrastructure"].description + catalogue,
    )

