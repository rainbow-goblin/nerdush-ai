from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import uuid

import redis.asyncio as redis

from nerdush.checkmk import LivestatusClient, TopologyService
from nerdush.config import load_settings
from nerdush.discovery.service import DiscoveryOrchestrator
from nerdush.network import NetworkDiscoveryService
from nerdush.topology import TopologyRepository


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m nerdush.discovery")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="start quick or full discovery")
    run.add_argument("--mode", choices=("quick", "full"), default="full")
    run.add_argument("--force", action="store_true")
    run.add_argument("--wait", action="store_true", help="run in foreground")
    worker = sub.add_parser("_worker")
    worker.add_argument("--run-id", required=True)
    worker.add_argument("--mode", choices=("quick", "full"), required=True)
    worker.add_argument("--force", action="store_true")
    inventory = sub.add_parser("inventory-build")
    inventory.add_argument("--force", action="store_true")
    status = sub.add_parser("status")
    status.add_argument("--run-id", default="latest")
    results = sub.add_parser("results")
    results.add_argument("--run-id", default="latest")
    hosts = sub.add_parser("hosts")
    hosts.add_argument("--unaccounted", action="store_true")
    hosts.add_argument("--limit", type=int, default=500)
    hosts.add_argument("--raw", action="store_true")
    host = sub.add_parser("host")
    host.add_argument("name")
    host.add_argument("--raw", action="store_true")
    errors = sub.add_parser("errors")
    errors.add_argument("--run-id", default="latest")
    diff = sub.add_parser("diff")
    diff.add_argument("--previous", action="store_true")
    diff.add_argument("--raw", action="store_true")
    return parser


def _runtime():
    settings = load_settings()
    runtime = redis.from_url(
        settings.redis.url,
        db=settings.redis.runtime_db,
        decode_responses=True,
    )
    topology = TopologyService(
        LivestatusClient(
            settings.checkmk.livestatus_socket,
            timeout_seconds=settings.checkmk.query_timeout_seconds,
            max_concurrent_queries=settings.checkmk.max_concurrent_queries,
        )
    )
    network = NetworkDiscoveryService(runtime, settings.network_discovery)
    repository = TopologyRepository(runtime, settings.topology)
    orchestrator = DiscoveryOrchestrator(
        redis_client=runtime,
        topology=topology,
        network=network,
        repository=repository,
        settings=settings.topology,
    )
    return runtime, repository, orchestrator


async def _main(args: argparse.Namespace) -> int:
    runtime, repository, orchestrator = _runtime()
    try:
        if args.command == "run" and not args.wait:
            run_id = str(uuid.uuid4())
            acquired = await runtime.set(
                orchestrator.lock_key, run_id, nx=True, ex=7200
            )
            if not acquired:
                active = await runtime.get(orchestrator.lock_key)
                raise RuntimeError(f"another discovery run is active: {active}")
            await repository.save_run(
                run_id,
                {
                    "run_id": run_id,
                    "mode": args.mode,
                    "force": bool(args.force),
                    "state": "queued",
                    "started_at": None,
                    "finished_at": None,
                    "generation": None,
                    "steps": {},
                    "errors": [],
                },
            )
            command = [
                sys.executable,
                "-m",
                "nerdush.discovery",
                "_worker",
                "--run-id",
                run_id,
                "--mode",
                args.mode,
            ]
            if args.force:
                command.append("--force")
            try:
                subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except Exception:
                if await runtime.get(orchestrator.lock_key) == run_id:
                    await runtime.delete(orchestrator.lock_key)
                raise
            print(json.dumps({"run_id": run_id, "state": "queued"}, ensure_ascii=False))
            return 0
        if args.command in {"run", "_worker"}:
            value = await orchestrator.run(
                mode=args.mode,
                force=args.force,
                run_id=getattr(args, "run_id", None),
            )
        elif args.command == "inventory-build":
            value = await orchestrator.inventory_build(force=args.force)
        elif args.command in {"status", "results"}:
            value = await repository.get_run(args.run_id)
        elif args.command == "errors":
            run = await repository.get_run(args.run_id)
            value = {
                "run_id": (run or {}).get("run_id"),
                "errors": (run or {}).get("errors", []),
            }
        elif args.command == "hosts":
            if args.unaccounted:
                value = (
                    await repository.get_unaccounted(args.limit)
                    if args.raw
                    else await repository.get_unaccounted_compact(args.limit)
                )
            else:
                value = await repository.list_hosts(
                    args.limit,
                    compact=not args.raw,
                )
        elif args.command == "host":
            node = await repository.resolve_asset(args.name)
            value = (
                (
                    await repository.get_subgraph(str(node["id"]), depth=1)
                    if args.raw
                    else await repository.get_subgraph_compact(
                        str(node["id"]), depth=1
                    )
                )
                if node
                else {"error": "host_not_found", "query": args.name}
            )
        elif args.command == "diff":
            value = (
                await repository.diff_previous()
                if args.raw
                else await repository.diff_previous_compact()
            )
        else:
            raise RuntimeError("unsupported command")
        print(json.dumps(value, ensure_ascii=False, indent=2, default=str))
        return 0 if value is not None else 1
    finally:
        await runtime.aclose()


def main() -> None:
    raise SystemExit(asyncio.run(_main(_parser().parse_args())))


if __name__ == "__main__":
    main()
