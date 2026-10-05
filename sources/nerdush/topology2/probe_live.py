"""Read one selected check twice through ordinary properties, without triggering checks."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter

import yaml

from nerdush import __version__

from .catalogue import load_catalogue
from .dump import as_tree
from .livestatus import build_reader
from .model import Snapshot
from .records import Check, MonitoringTarget


async def probe_live(snapshot: Snapshot, reader, host_name: str, service_name: str) -> dict:
    """Wait for two independent same-access reads and verify that static serialization is unchanged."""
    hosts = [h for h in (*snapshot.hosts.values(), *snapshot.monitoring_targets.values()) if h.name == host_name]
    if len(hosts) != 1:
        raise ValueError("probe requires exactly one matching graph owner")
    host = hosts[0]
    services = host.services if hasattr(host, "services") else host.checks
    service = services[service_name]
    before = as_tree(snapshot, reader.catalogue.declaration)

    def consume(_):
        readings = []
        for sequence in (1, 2):
            started = perf_counter()
            observation = service.live
            readings.append({"sequence": sequence, "elapsed_s": perf_counter() - started,
                             "observation": asdict(observation)})
        return readings

    readings = await snapshot.request(reader, consume)
    unchanged = as_tree(snapshot, reader.catalogue.declaration) == before
    if not unchanged:
        raise RuntimeError("live probe modified the static graph")
    return {"version": __version__, "host": host_name, "service": service_name,
            "reads": readings, "static_graph_unchanged": unchanged,
            "note": "Each access queries Livestatus anew. Monitoring measurements may share the same last_check."}


def main(argv: list[str] | None = None) -> int:
    """Use only the Checkmk config section and save selected results and correlated logs."""
    parser = argparse.ArgumentParser(description=__doc__)
    source_dir = Path(__file__).resolve().parents[2]
    parser.add_argument("--config", type=Path, default=source_dir / "config.yml")
    parser.add_argument("--catalogue", type=Path, default=source_dir / "topology_spec/queries.yml")
    parser.add_argument("--host", required=True)
    parser.add_argument("--service", required=True)
    parser.add_argument("--output", type=Path, default=Path("/opt/nerdush") /
                        f"topology2-live-probe-{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}.json")
    args = parser.parse_args(argv)
    if args.output.exists() or args.output.with_suffix(".log").exists():
        parser.error("output files already exist; choose a new --output path")
    from nerdush.config import CheckmkSettings

    with args.config.open(encoding="utf-8") as stream:
        config = yaml.safe_load(stream)
    if not isinstance(config, dict) or not isinstance(config.get("checkmk"), dict):
        parser.error("config must contain the checkmk section")
    settings = CheckmkSettings.model_validate(config["checkmk"])
    catalogue = load_catalogue(args.catalogue)
    reader = build_reader(settings.livestatus_socket, catalogue,
                          timeout_seconds=settings.query_timeout_seconds,
                          max_concurrent=settings.max_concurrent_queries)
    # The operator selects a binding, not a fabricated hardware asset. Query
    # identity validation confirms that each response is this exact check.
    target = MonitoringTarget(name=args.host, criticality="unknown", checks={args.service: Check(
        kind="checkmk_check", source=f"livestatus:services:{args.host}:{args.service}",
        checkmk_host_name=args.host, checkmk_description=args.service,
    )})
    snapshot = Snapshot(monitoring_targets={args.host: target})
    args.output.parent.mkdir(parents=True, exist_ok=True)
    log_path = args.output.with_suffix(".log")
    with log_path.open("x", encoding="utf-8") as stream:
        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logger = logging.getLogger("nerdush.topology2")
        previous_level = logger.level
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        try:
            result = asyncio.run(probe_live(snapshot, reader, args.host, args.service))
        finally:
            logger.removeHandler(handler)
            logger.setLevel(previous_level)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    print(f"Results: {args.output}\nTrace: {log_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
