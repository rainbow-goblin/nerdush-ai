#!/usr/bin/env python3
"""Collect four independent topology2 dumps using the running bot container.

On the Docker host:
    python3 dump_graph_sources.py --container nerdush-ai --output /opt/nerdush

Optional --bot-dir and --config refer to paths INSIDE the container.
Output is copied to the host even when /opt/nerdush is not a bind mount.
Inside a container, use --in-container to write directly to --output.

Uses the installed bot's collectors/schema, credentials, timeouts and limits.
Livestatus hosts/inventory also supply routing metadata (names, addresses and
access classification) for the other sources. Their graph builders receive no
Checkmk inventory, services or monitoring fields, and no previous snapshot.
No Redis, graph publication, public inventory promotion or deployment occurs.
Ansible collects setup facts; SNMP/NETCONF cover the targets supported by the
bot's current routing policy. Unclassified/unsupported targets are reported.
Each ZIP contains graph2.json, manifest.json, runs.json and collection.json.
The exit code is 1 if any collection failed, was partial or had no targets.
Requires the bot's topology2 enrichment APIs (tested against version 1.0.78).
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import logging
import os
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

SOURCES = ("checkmk", "ansible_facts", "snmp", "netconf")


def dump_name(source: str, run_id: str) -> str:
    label = "check_mk" if source == "checkmk" else source
    return f"nerdush-graph2-{label}-{run_id}.zip"


def bot_modules(bot_dir: Path | None):
    """Find bind-mounted sources without assuming the container working dir."""
    roots = ([bot_dir] if bot_dir else []) + [
        Path.cwd(), Path("/opt/nerdush/bot"), Path("/opt/nerdush"),
        Path("/app"), Path("/usr/src/app"),
    ]
    for root in roots:
        for candidate in (root / "sources", root):
            if (candidate / "nerdush" / "config.py").is_file():
                sys.path.insert(0, str(candidate))
                return importlib.import_module("nerdush.config")
    return importlib.import_module("nerdush.config")


def collector_settings(settings, source: str):
    """Enable one acquisition source in a private, in-memory settings copy."""
    topology = settings.topology
    if topology.enrichment is None:
        raise ValueError("topology.enrichment configuration is required")
    policy = topology.enrichment.model_copy(update={
        "enabled": True,
        "identity_store_key": None,
        "include_inventory_hosts": True,
        "sources": {name: name == source for name in SOURCES[1:]},
    })
    return topology.model_copy(update={
        "enrichment": policy,
        "ansible_facts_enabled": source == "ansible_facts",
        "snmp_tools_enabled": source == "snmp",
        "juniper_netconf_enabled": source == "netconf",
        "service_probes_enabled": False,
        "checkmk_agent_probe_enabled": False,
        "snmp_probe_enabled": False,
    })


def eligible(target, source: str) -> bool:
    """Match GraphEnricher.acquire's source-specific target selection."""
    if source == "ansible_facts":
        return target.method in {"linux", "freebsd", "truenas"}
    if source == "netconf":
        return target.method == "junos"
    return target.method in {"snmp", "junos"}


async def acquire_source(settings, source, bootstrap, catalogue):
    from nerdush.topology2.build import build
    from nerdush.topology2.enrichment import GraphEnricher
    from nerdush.topology2.sources import RawData

    enricher = GraphEnricher(collector_settings(settings, source), catalogue.declaration)
    acquired = None
    try:
        acquired = await enricher.acquire(bootstrap, previous=None)
        targets = acquired.plan.targets
        selected = [target for target in targets if eligible(target, source)]
        acquired.selected = {target.name: target for target in selected}
        # Directory metadata may select a transport but cannot become inventory.
        raw = RawData(hosts={target.name: {"_inventory_only": True} for target in selected})
        snapshot = build(raw, catalogue=catalogue, enrichment=acquired)
        # The builder records an empty Checkmk services map even for inventory-
        # only hosts. Exclude this synthetic observation from source provenance.
        if any(key[1] != source and observation.value
               for key, observation in snapshot.inventory_observations.items()):
            raise RuntimeError("unexpected inventory source in isolated graph")
        snapshot.inventory_observations = {
            key: value for key, value in snapshot.inventory_observations.items() if key[1] == source
        }
        snapshot.inventory_origins = {
            key: {path: origin for path, origin in origins.items() if origin.get("source") == source}
            for key, origins in snapshot.inventory_origins.items()
        }
        for name, reason in list(snapshot.skipped_hosts.items()):
            if reason.startswith("Check_MK inventory is absent"):
                snapshot.skipped_hosts[name] = (
                    f"{source}: no usable hardware identity in this collection"
                )
        metadata = {
            "routing": "Checkmk directory metadata and configured Ansible baseline; probes disabled",
            "targets": [target.name for target in selected],
            "excluded_targets": [
                {"name": target.name, "method": target.method}
                for target in targets if not eligible(target, source)
            ],
            "source_states": snapshot.inventory_report.get("sources", []),
        }
        return snapshot, metadata
    finally:
        await enricher.rollback_inventory(acquired)


def save_dump(snapshot, metadata: dict, output: Path, catalogue):
    """Atomically save the bot's native dump plus source selection metadata."""
    from nerdush.topology2.dump import write_graph2_dump

    descriptor, staged = tempfile.mkstemp(prefix=".graph-dump-", dir=output.parent)
    try:
        with os.fdopen(descriptor, "w+b") as stream:
            write_graph2_dump(snapshot, None, stream, declaration=catalogue.declaration)
        with ZipFile(staged, "a", ZIP_DEFLATED) as archive:
            archive.writestr("collection.json", json.dumps(metadata, ensure_ascii=False, indent=2))
        os.replace(staged, output)
    finally:
        Path(staged).unlink(missing_ok=True)


async def collect_all(args) -> int:
    config = bot_modules(args.bot_dir)
    settings = config.load_settings(args.config)
    from nerdush.topology2.build import build, collect
    from nerdush.topology2.catalogue import default_catalogue
    from nerdush.topology2.livestatus import build_reader
    from nerdush.topology2.model import Snapshot
    from nerdush.topology2.sources import RawData

    catalogue = default_catalogue()
    args.output.mkdir(parents=True, exist_ok=True)
    bootstrap = RawData()
    problems = False
    for source in SOURCES:
        print(f"Collecting {source} ...", flush=True)
        metadata = {"source": source, "started_at": datetime.now(UTC).isoformat(),
                    "previous_snapshot": False}
        try:
            if source == "checkmk":
                reader = build_reader(
                    settings.checkmk.livestatus_socket, catalogue,
                    timeout_seconds=settings.checkmk.query_timeout_seconds,
                    max_concurrent=settings.checkmk.max_concurrent_queries,
                )
                bootstrap = await collect(reader)
                snapshot = build(bootstrap, catalogue=catalogue)
                metadata.update(routing="Checkmk Livestatus", targets=list(bootstrap.hosts))
            else:
                snapshot, details = await acquire_source(settings, source, bootstrap, catalogue)
                metadata.update(details)
            if not metadata["targets"]:
                metadata["status"] = "no_targets"
            elif (snapshot.source_failures or snapshot.skipped_hosts or
                  any(row.get("state") != "ok" for row in metadata.get("source_states", []))):
                metadata["status"] = "partial"
            else:
                metadata["status"] = "ok"
        except Exception as exc:  # noqa: BLE001 - isolate each collector's failure
            # Keep four reviewable dumps and continue after a source failure.
            # Exception messages can contain connection variables: retain type only.
            snapshot = Snapshot(source_failures={source: type(exc).__name__})
            metadata.update(status="failed", error_type=type(exc).__name__)
        metadata.update(finished_at=datetime.now(UTC).isoformat(),
                        hosts=len(snapshot.hosts), skipped_hosts=snapshot.skipped_hosts)
        path = args.output / dump_name(source, args.run_id)
        save_dump(snapshot, metadata, path, catalogue)
        print(f"{source}: {metadata['status']}; hosts={len(snapshot.hosts)}; {path}", flush=True)
        problems |= metadata["status"] != "ok"
    return int(problems)


def through_container(args) -> int:
    """Feed this script to docker exec; copy results to the Docker host."""
    args.output.mkdir(parents=True, exist_ok=True)
    remote = f"/tmp/nerdush-source-dumps-{args.run_id}"
    command = ["docker", "exec", "-i", args.container, "python3", "-",
               "--in-container", "--output", remote, "--run-id", args.run_id]
    for flag, value in (("--config", args.config), ("--bot-dir", args.bot_dir)):
        if value:
            command.extend([flag, str(value)])
    completed = subprocess.run(command, input=Path(__file__).read_bytes(), check=False)
    failed = completed.returncode != 0
    copied = 0
    for source in SOURCES:
        name = dump_name(source, args.run_id)
        descriptor, staged = tempfile.mkstemp(prefix=".graph-dump-", dir=args.output)
        os.close(descriptor)
        try:
            result = subprocess.run(["docker", "cp", f"{args.container}:{remote}/{name}", staged],
                                    check=False)
            if result.returncode:
                failed = True
                continue
            os.chmod(staged, 0o600)
            os.replace(staged, args.output / name)
            copied += 1
            print(f"Saved: {args.output / name}", flush=True)
        finally:
            Path(staged).unlink(missing_ok=True)
    if copied == len(SOURCES):
        subprocess.run(["docker", "exec", args.container, "python3", "-c",
                        "import shutil,sys; shutil.rmtree(sys.argv[1])", remote], check=False)
    else:
        print(f"Copied {copied}/4 dumps; remaining results are in {args.container}:{remote}",
              file=sys.stderr)
    return int(failed)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--container", default="nerdush-ai", help="running Docker container")
    parser.add_argument("--output", type=Path, default=Path("/opt/nerdush"), help="host output directory")
    parser.add_argument("--config", type=Path, help="bot config.yml inside the container")
    parser.add_argument("--bot-dir", type=Path, help="bot checkout or sources directory inside the container")
    parser.add_argument("--in-container", action="store_true", help="collect directly in the current environment")
    parser.add_argument("--run-id", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    args.run_id = args.run_id or f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid4().hex[:8]}"
    if any(character not in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz-_" for character in args.run_id):
        parser.error("invalid run id")
    logging.basicConfig(level=logging.ERROR)
    try:
        return asyncio.run(collect_all(args)) if args.in_container else through_container(args)
    except (OSError, RuntimeError, ValueError, TypeError, ImportError) as exc:
        print(f"Dump command failed: {type(exc).__name__}; check container, bot path and configuration",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
