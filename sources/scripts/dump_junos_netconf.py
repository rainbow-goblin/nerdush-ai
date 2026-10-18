#!/usr/bin/env python3
"""Dump read-only Junos NETCONF replies using the bot's inventory and SSH code.

From sources/scripts inside the bot container:
    python3 dump_junos_netconf.py junos-314

Each RPC runs sequentially in its own SSH session so an unsupported operation
does not hide replies from other operations. Inspect output before sharing:
operational data can contain internal addresses and configuration can contain
secrets. Committed configuration requires --include-config.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING
from xml.etree import ElementTree as ET

# Permit execution directly from sources/scripts without installing the bot.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if TYPE_CHECKING:
    from nerdush.config import TopologySettings
    from nerdush.discovery.netconf_openssh import NetconfRequest


OPERATIONS = (
    "system",
    "chassis",
    "alarms",
    "environment",
    "routing_engine",
    "storage",
    "interfaces",
    "lldp",
    "lacp",
    "bgp_summary",
    "ospf_neighbors",
    "isis_adjacencies",
    "route_summary",
    "vlans",
    "uptime",
    "fpc",
    "bfd_sessions",
    "ospf_interfaces",
    "ospf_overview",
    "ipv6_neighbors",
    "ldp_neighbors",
    "security_zones",
)
EXTRA_RPCS = {
    "interfaces_detail": "<get-interface-information><detail/></get-interface-information>",
}


# Produce requests for this module's workflow.
def _requests(include_config: bool, extra_information_rpcs: list[str] | None = None) -> dict[str, NetconfRequest]:
    from nerdush.discovery.netconf_openssh import NetconfRequest
    from nerdush.discovery.netconf_tools import build_diagnostic_request

    requests = {name: build_diagnostic_request(name) for name in OPERATIONS}
    requests.update(
        (name, NetconfRequest(f"nerdush-dump-{name}", body))
        for name, body in EXTRA_RPCS.items()
    )
    for tag in extra_information_rpcs or []:
        requests[tag] = build_diagnostic_request("operational_rpc", selector=tag)
    if include_config:
        requests["committed_config"] = NetconfRequest(
            "nerdush-dump-committed-config",
            '<get-configuration database="committed"/>',
        )
    return requests


# Produce topology for this module's workflow.
def _topology(config_path: Path) -> TopologySettings:
    import yaml

    from nerdush.config import TopologySettings, _resolve_runtime_paths

    data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    _resolve_runtime_paths(data)
    return TopologySettings.model_validate(data.get("topology", {}))


# Run the command-line entry point for this module.
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", help="exact hostname or address in juniper_netconf inventory")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(
            os.environ.get(
                "NERDUSH_CONFIG", Path(__file__).resolve().parents[1] / "config.yml"
            )
        ),
        help="bot config.yml (default: NERDUSH_CONFIG or sources/config.yml)",
    )
    parser.add_argument("--output", type=Path, help="directory for the XML replies")
    parser.add_argument(
        "--include-config", action="store_true",
        help="also dump committed configuration; may contain secrets",
    )
    parser.add_argument(
        "--rpc", action="append", default=[], metavar="GET_INFORMATION_TAG",
        help="additional guarded read-only Junos information RPC tag; may be repeated",
    )
    args = parser.parse_args(argv)

    from nerdush.discovery.netconf_openssh import (
        execute_netconf_requests,
        target_from_inventory,
    )

    settings = _topology(args.config)
    target = target_from_inventory(settings.runtime_inventory_path, args.host)
    if target is None:
        parser.error(
            f"{args.host!r} is not a unique juniper_netconf inventory host "
            f"in {settings.runtime_inventory_path}"
        )
    safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", target.name)
    output = args.output or Path(f"netconf-{safe_name}")
    output.mkdir(parents=True, exist_ok=True)

    successes = 0
    try:
        requests = _requests(args.include_config, args.rpc)
    except ValueError as exc:
        parser.error(str(exc))
    for name, request in requests.items():
        for suffix in (".xml", ".error.xml", ".error.txt"):
            (output / f"{name}{suffix}").unlink(missing_ok=True)
        try:
            replies = execute_netconf_requests(
                target,
                (request,),
                ssh_binary=settings.juniper_netconf_ssh_binary,
                ssh_common_args=settings.juniper_netconf_ssh_common_args,
                timeout_seconds=settings.juniper_netconf_timeout_seconds,
            )
            reply = replies.get(request.message_id)
            if reply is None:
                raise RuntimeError("NETCONF RPC reply was not received")
            response = ET.tostring(reply, encoding="unicode")
            if any(
                element.tag.rsplit("}", 1)[-1] == "rpc-error"
                for element in reply.iter()
            ):
                (output / f"{name}.error.xml").write_text(response, encoding="utf-8")
                print(f"{name}: rpc-error", file=sys.stderr)
                continue
            (output / f"{name}.xml").write_text(response, encoding="utf-8")
            successes += 1
            print(f"{name}: OK")
        except (OSError, RuntimeError, ET.ParseError) as exc:
            (output / f"{name}.error.txt").write_text(
                f"{type(exc).__name__}: {exc}\n", encoding="utf-8"
            )
            print(f"{name}: {type(exc).__name__}", file=sys.stderr)
    print(f"Saved {successes} replies to {output}")
    return 0 if successes else 1


if __name__ == "__main__":
    raise SystemExit(main())
