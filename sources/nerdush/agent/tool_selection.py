"""Select data capabilities inside the primary model loop, independently of persona."""
from __future__ import annotations

import json
import logging
from typing import Literal

from langchain.agents.middleware import AgentMiddleware, AgentState
from langchain.tools import ToolRuntime
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool
from langgraph.types import Command

from nerdush.observability import current_request_id

from .progress import progress_operation
from .runtime_context import AgentRuntimeContext

logger = logging.getLogger(__name__)
ToolDomain = Literal["infrastructure", "web"]


class ToolSelectionState(AgentState):
    """Invocation-local capabilities; fresh state is supplied for every user request."""
    tool_domains: list[str]


def initial_domains(intent: dict) -> list[str]:
    """Use task intent only; old semantic-cache entries remain compatible."""
    domains = set(intent.get("tool_domains", []))
    if intent.get("request_type") in {"infrastructure_query", "network_diagnostics", "incident_investigation", "root_cause_analysis"}:
        domains.add("infrastructure")
    if intent.get("request_type") == "web_search":
        domains.add("web")
    return sorted(domains & {"infrastructure", "web"})


def domain(name: str) -> str:
    """Keep public web search separate from environment evidence."""
    return "web" if name == "search_web" else "infrastructure"


@tool
async def request_tools(domains: list[ToolDomain], runtime: ToolRuntime[AgentRuntimeContext, ToolSelectionState]) -> Command:
    """Enable data tools needed for the current task: infrastructure for this environment's
    inventory, topology or monitoring; web for internet search through Tavily. Ordinary
    dialogue, writing, translation and explanations need neither. Call this only when
    the needed tools are not already visible. You may request both for a mixed task.
    The classifier's recommendation is provisional; correct it here without asking the user.
    """
    selected = sorted(set(runtime.state.get("tool_domains", [])) | set(domains))
    logger.info("TOOL_DOMAINS_SELECTED request_id=%s domains=%s", current_request_id(), selected)
    with progress_operation("routing", node="tool_domains", domains=selected):
        pass
    names = [item if isinstance(item, str) else item.name for item in runtime.tools]
    available = [name for name in names if name != "request_tools" and domain(name) in selected]
    missing = [d for d in selected if not any(domain(name) == d for name in available)]
    return Command(update={"tool_domains": selected, "messages": [ToolMessage(
        content=json.dumps({"enabled_domains": selected, "available_tools": available, "unavailable_domains": missing,
                            "instruction": "Use available tools now; report unavailable domains without requesting them again. This is not infrastructure evidence."}),
        tool_call_id=runtime.tool_call_id, name="request_tools")]})


class ToolSelectionMiddleware(AgentMiddleware):
    """Expose only requested schemas and enforce that boundary at execution."""
    state_schema = ToolSelectionState

    async def awrap_model_call(self, request, handler):
        """Bind only the schemas enabled in this invocation state."""
        selected = request.state.get("tool_domains", [])
        visible = [t for t in request.tools if t.name == "request_tools" or domain(t.name) in selected]
        return await handler(request.override(tools=visible))

    async def awrap_tool_call(self, request, handler):
        """Require capability selection before executing a hidden data tool."""
        name = request.tool_call["name"]
        if name != "request_tools" and domain(name) not in request.state.get("tool_domains", []):
            return ToolMessage(content='{"error":"tool_domain_not_enabled","instruction":"Call request_tools for the required domain, then retry."}',
                               tool_call_id=request.tool_call["id"], name=name, status="error")
        return await handler(request)
