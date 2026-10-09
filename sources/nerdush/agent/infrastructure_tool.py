"""Register infrastructure exchange using the common YAML argument standard."""

from __future__ import annotations

from langchain_core.tools import StructuredTool

from nerdush.infrastructure_query.declaration import InfrastructureDeclaration
from nerdush.standards import InterfaceStandard

from .tool_execution import execute_tool
from .topology2_tool import graph_scope


def register_infrastructure_tool(
    service, *, tool_logging, tool_result_encoding,
    standard: InterfaceStandard, declaration: InfrastructureDeclaration,
):
    """Expose one shared data service, keeping schema declarations out of Python."""
    arguments = standard.tool_arguments("query_infrastructure", declaration)

    async def query_infrastructure(**supplied) -> str:
        """Apply the declared schema before crossing the common execution boundary."""
        values = standard.resolve_call("query_infrastructure", supplied)
        return await execute_tool(
            "query_infrastructure", values,
            lambda: service.query(values["query"], scope=graph_scope()),
            # The declared exchange keeps arrays as arrays; generic table
            # compression belongs to tools without this structural standard.
            tool_logging, standard.document["model_delivery"]["encoding"], cache_enabled=False,
            result_normalizer=standard.normalize_result,
        )

    return StructuredTool.from_function(
        name="query_infrastructure", coroutine=query_infrastructure,
        args_schema=arguments,
        description=(declaration.tools["query_infrastructure"].description
                     + "\n\nDECLARED EXTENDED LQL HEADERS (from query.yml): "
                     + ", ".join(sorted(service.protocol["headers"]))
                     + "\nSPECIAL GET PATHS: "
                     + ", ".join(sorted(service.protocol["special_paths"]))
                     + "\n\n" + service.graph.schema.model_catalogue()),
    )
