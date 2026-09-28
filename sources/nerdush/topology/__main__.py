from __future__ import annotations

import argparse
import asyncio
import json

import redis.asyncio as redis

from nerdush.config import load_settings
from nerdush.topology.context_audit import audit_fleet_context
from nerdush.topology.export import (
    project_host_detail,
    select_view,
    write_json,
    write_svg,
)
from nerdush.topology.repository import TopologyRepository


# Run the requested value.
async def _run(args: argparse.Namespace) -> int:
    settings = load_settings()
    runtime = redis.from_url(
        settings.redis.url,
        db=settings.redis.runtime_db,
        decode_responses=True,
    )
    try:
        repository = TopologyRepository(runtime, settings.topology)
        graph = await repository.get_graph()
        if not graph:
            raise RuntimeError("no published topology; run nerdush.discovery first")

        if args.command == "context-audit":
            passports = await repository.fleet_host_passports()
            windows = {
                name: int(
                    definition.context_length
                    or settings.agent.conversation_segments.context_length
                )
                for name, definition in settings.llm.models.items()
                if definition.capability == "chat"
            }
            report = audit_fleet_context(
                graph,
                passports,
                model_context_windows=windows,
                chars_per_token=settings.agent.conversation_segments.chars_per_token,
            )
            if args.output:
                target = write_json(report, args.output)
                print(
                    json.dumps(
                        {
                            "state": "completed",
                            "path": str(target),
                            "generation": graph.get("generation"),
                            "host_passports": len(passports),
                        },
                        ensure_ascii=False,
                    )
                )
            else:
                print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0

        selected_view = args.view or ("all" if args.format == "json" else "overview")
        network_groups = [
            item.model_dump(include={"id", "name", "cidr"})
            for item in settings.network_discovery.networks
        ]
        include_external = args.include_external
        if include_external is None:
            include_external = selected_view in {"l2", "network"} or bool(
                args.host and args.format == "svg"
            )

        if args.host:
            node = await repository.resolve_asset(args.host)
            if not node:
                raise RuntimeError(f"asset not found: {args.host}")
            graph = (
                project_host_detail(
                    graph,
                    str(node["id"]),
                    depth=args.depth,
                    include_external=include_external,
                    network_groups=network_groups,
                )
                if args.format == "svg"
                else await repository.get_subgraph(str(node["id"]), depth=args.depth)
            )
        elif selected_view != "all":
            graph = select_view(
                graph,
                selected_view,
                include_external=include_external,
                include_isolated=args.include_isolated,
                network_groups=network_groups,
            )

        target = (
            write_json(graph, args.output)
            if args.format == "json"
            else write_svg(graph, args.output)
        )
        print(
            json.dumps(
                {
                    "state": "completed",
                    "path": str(target),
                    "generation": graph.get("generation"),
                    "view": graph.get("view", selected_view),
                    "nodes": len(graph.get("nodes", [])),
                    "edges": len(graph.get("edges", [])),
                },
                ensure_ascii=False,
            )
        )
        return 0
    finally:
        await runtime.aclose()


# Run the command-line entry point for this module.
def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m nerdush.topology")
    sub = parser.add_subparsers(dest="command", required=True)
    export = sub.add_parser("export")
    export.add_argument("--format", choices=("json", "svg"), required=True)
    export.add_argument(
        "--view",
        choices=(
            "all",
            "overview",
            "l2",
            "network",
            "dependencies",
            "unaccounted",
        ),
        help=(
            "projection to export; defaults to all for JSON and overview for "
            "SVG. network is a compatibility alias for l2"
        ),
    )
    export.add_argument("--host")
    export.add_argument("--depth", type=int, default=1)
    external = export.add_mutually_exclusive_group()
    external.add_argument(
        "--include-external",
        action="store_true",
        dest="include_external",
        default=None,
        help="include unresolved LLDP/external assets",
    )
    external.add_argument(
        "--exclude-external",
        action="store_false",
        dest="include_external",
        help="hide unresolved LLDP/external assets",
    )
    export.add_argument(
        "--include-isolated",
        action="store_true",
        help="include hosts without topology links in overview",
    )
    export.add_argument("--output", required=True)
    audit = sub.add_parser(
        "context-audit",
        help="compare compact and lossless full-fleet LLM context sizes",
    )
    audit.add_argument(
        "--output",
        help="optional JSON report path; prints the full report when omitted",
    )
    args = parser.parse_args()
    raise SystemExit(asyncio.run(_run(args)))


if __name__ == "__main__":
    main()
