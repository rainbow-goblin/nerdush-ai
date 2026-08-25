from __future__ import annotations

import argparse
import asyncio
import json

import redis.asyncio as redis

from nerdush.config import load_settings
from nerdush.topology.export import select_view, write_json, write_svg
from nerdush.topology.repository import TopologyRepository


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
        if args.host:
            node = await repository.resolve_asset(args.host)
            if not node:
                raise RuntimeError(f"asset not found: {args.host}")
            graph = await repository.get_subgraph(str(node["id"]), depth=args.depth)
        elif args.view != "all":
            graph = select_view(graph, args.view)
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
                },
                ensure_ascii=False,
            )
        )
        return 0
    finally:
        await runtime.aclose()


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m nerdush.topology")
    sub = parser.add_subparsers(dest="command", required=True)
    export = sub.add_parser("export")
    export.add_argument("--format", choices=("json", "svg"), required=True)
    export.add_argument(
        "--view",
        choices=("all", "network", "dependencies", "unaccounted"),
        default="all",
    )
    export.add_argument("--host")
    export.add_argument("--depth", type=int, default=2)
    export.add_argument("--output", required=True)
    args = parser.parse_args()
    raise SystemExit(asyncio.run(_run(args)))


if __name__ == "__main__":
    main()
