#!/usr/bin/env python3
"""Inspect and locally invoke configured Nerdush tools."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from nerdush.bootstrap import build_container
from nerdush.config import load_settings
from nerdush.organization import operator_scope
from nerdush.tool_cli import describe_tool, describe_tools, invoke_tool


# Produce parser for this module's workflow.
def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "Run inside the nerdush-ai container. This CLI is local-only; "
            "Telegram never accepts arbitrary tool name/argument execution."
        ),
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "config.yml",
        help="Nerdush YAML configuration (default: sources/config.yml)",
    )
    parser.add_argument("--organization", help="Configured organization; required when more than one exists")
    commands = parser.add_subparsers(dest="command", required=True)

    listing = commands.add_parser("list", help="List configured runtime tools")
    listing.add_argument("--json", action="store_true", help="Print complete JSON metadata")

    describe = commands.add_parser(
        "describe",
        help="Show the exact LLM description and JSON argument schema for one tool",
    )
    describe.add_argument("tool", help="Exact tool name")
    describe.add_argument("--json", action="store_true", help="Print complete JSON metadata")

    run = commands.add_parser("run", help="Invoke one tool locally with JSON arguments")
    run.add_argument("tool", help="Exact tool name")
    run.add_argument(
        "--args",
        default="{}",
        help="JSON object, @path/to/file.json, or - to read JSON from stdin",
    )
    run.add_argument("--compact", action="store_true", help="Print JSON on one line")
    return parser


# Produce arguments for this module's workflow.
def _arguments(value: str) -> dict[str, Any]:
    if value == "-":
        raw = sys.stdin.read()
    elif value.startswith("@"):
        raw = Path(value[1:]).read_text(encoding="utf-8")
    else:
        raw = value
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"--args must contain valid JSON: {exc.msg}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("--args must be a JSON object")
    return parsed


# Produce print description for this module's workflow.
def _print_description(item: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(item, ensure_ascii=False, indent=2, sort_keys=True))
        return
    print(f"name: {item['name']}")
    print(f"visibility: {item['visibility']}")
    print(f"llm_visible: {str(item['llm_visible']).lower()}")
    print(f"cli_runnable: {str(item['cli_runnable']).lower()}")
    print("\ndescription:")
    print(item["description"] or "(no description)")
    print("\narguments_schema:")
    print(json.dumps(item["arguments_schema"], ensure_ascii=False, indent=2, sort_keys=True))


# Run the requested value.
async def _run(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    container = build_container(settings)
    with operator_scope(settings, getattr(args, "organization", None)):
        return await _run_scoped(args, container)


async def _run_scoped(args, container):
    try:
        if args.command == "list":
            tools = describe_tools(container.agent)
            if args.json:
                print(json.dumps(tools, ensure_ascii=False, indent=2, sort_keys=True))
            else:
                for item in tools:
                    marker = "llm" if item["llm_visible"] else "internal"
                    runnable = "" if item["cli_runnable"] else " (CLI execution disabled)"
                    print(f"{item['name']} [{marker}]{runnable}")
                    print(f"  {item['description']}")
            return 0
        if args.command == "describe":
            _print_description(describe_tool(container.agent, args.tool), as_json=args.json)
            return 0
        arguments = _arguments(args.args)
        if args.tool == "query_infrastructure":
            await container.topology2.initialize()
        result = await invoke_tool(container.agent, args.tool, arguments)
        # A local operator has no model window: emit the complete bounded result.
        if isinstance(result, dict) and result.get("result_ref"):
            from nerdush.agent.topology2_tool import graph_scope
            result = container.query_service.result(result["result_ref"], scope=graph_scope())
        print(
            json.dumps(
                result,
                ensure_ascii=False,
                indent=None if args.compact else 2,
                sort_keys=True,
                default=str,
            )
            if not isinstance(result, str)
            else result
        )
        return 0
    finally:
        container.topology2.close()
        await container.redis.close()


# Run the command-line entry point for this module.
def main() -> int:
    try:
        return asyncio.run(_run(_parser().parse_args()))
    except (OSError, PermissionError, TypeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
