"""Inspectable, local-only access to the configured Nerdush tool registry."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from pydantic import PydanticInvalidForJsonSchema

from nerdush.agent.tools import INTERNAL_RUNTIME_TOOL_NAMES

CLI_DENIED_TOOL_NAMES = frozenset({"consult_model"})


# Produce schema for this module's workflow.
def _schema(tool: object) -> dict[str, Any]:
    # tool_call_schema is the schema LangChain actually sends to the LLM: it
    # excludes ToolRuntime/InjectedToolArg parameters (e.g. the injected
    # `runtime` argument on the conversation-segment tools). The raw
    # args_schema includes those framework-injected fields and cannot be
    # turned into JSON Schema at all -- Pydantic has no representation for a
    # Callable-typed field (ToolRuntime carries a `stream_writer: Callable`),
    # so calling model_json_schema() on it raises PydanticInvalidForJsonSchema
    # for every tool that takes injected runtime context.
    schema = getattr(tool, "tool_call_schema", None) or getattr(tool, "args_schema", None)
    exporter = getattr(schema, "model_json_schema", None)
    if not callable(exporter):
        return {}
    try:
        value = exporter()
    except PydanticInvalidForJsonSchema as exc:
        # A remaining tool with a genuinely non-JSON-representable field
        # (e.g. another ToolRuntime-style injected argument) still reports
        # cleanly instead of crashing `list`/`describe` for every tool.
        return {"error": f"schema_unavailable: {exc}"}
    return value if isinstance(value, dict) else {}


# Produce description for this module's workflow.
def _description(tool: object) -> str:
    return str(getattr(tool, "description", "") or "").strip()


# Produce tool map for this module's workflow.
def _tool_map(agent: object) -> dict[str, object]:
    tools = getattr(agent, "_tools_by_name", {})
    if not isinstance(tools, Mapping):
        raise TypeError("agent tool registry is unavailable")
    return {str(name): tool for name, tool in tools.items()}


def describe_tools(agent: object) -> list[dict[str, Any]]:
    """Return registry metadata using the exact descriptions supplied to the LLM."""

    llm_visible = {str(getattr(tool, "name", "")) for tool in getattr(agent, "tools", [])}
    result: list[dict[str, Any]] = []
    for name, tool in sorted(_tool_map(agent).items()):
        internal = name in INTERNAL_RUNTIME_TOOL_NAMES
        result.append(
            {
                "name": name,
                "description": _description(tool),
                "arguments_schema": _schema(tool),
                "visibility": "internal" if internal else "llm",
                "llm_visible": name in llm_visible,
                "cli_runnable": name not in CLI_DENIED_TOOL_NAMES,
            }
        )
    return result


# Produce describe tool for this module's workflow.
def describe_tool(agent: object, name: str) -> dict[str, Any]:
    for item in describe_tools(agent):
        if item["name"] == name:
            return item
    raise ValueError(f"unknown tool: {name}")


async def invoke_tool(
    agent: object,
    name: str,
    arguments: Mapping[str, Any],
) -> object:
    """Invoke one configured tool from a local operator process only."""

    if name in CLI_DENIED_TOOL_NAMES:
        raise PermissionError(
            f"tool is not executable from CLI: {name}; use the normal model pipeline"
        )
    if not isinstance(arguments, Mapping):
        raise TypeError("tool arguments must be a JSON object")
    tool = _tool_map(agent).get(name)
    if tool is None:
        raise ValueError(f"unknown tool: {name}")
    invoke = getattr(tool, "ainvoke", None)
    if not callable(invoke):
        raise TypeError(f"tool is not asynchronously invokable: {name}")
    raw = await invoke(dict(arguments))
    text = _content_text(raw).strip()
    try:
        return json.loads(text)
    except (TypeError, ValueError, json.JSONDecodeError):
        return text


# Format the content text from value.
def _content_text(value: object) -> str:
    if isinstance(value, str):
        return value
    content = getattr(value, "content", value)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: list[str] = []
        for block in content:
            if isinstance(block, str):
                chunks.append(block)
            elif isinstance(block, Mapping) and block.get("text"):
                chunks.append(str(block["text"]))
        return "\n".join(chunks)
    return str(content)
