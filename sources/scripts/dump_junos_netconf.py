#!/usr/bin/env python3
"""Export read-only Junos NETCONF replies for offline collector development.

Install: python3 -m venv .venv && .venv/bin/pip install ncclient
Run: .venv/bin/python sources/scripts/dump_junos_netconf.py junos-314 USER

Uses SSH agent/default keys and known_hosts. Each RPC has its own output file;
unsupported RPCs are recorded separately. No configuration is requested unless
--include-config is given. Inspect the output for sensitive network details
before sharing it.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from xml.etree import ElementTree as ET


READ_ONLY_RPCS = {
    "system": "<get-system-information/>",
    "chassis": "<get-chassis-inventory><detail/></get-chassis-inventory>",
    "alarms": "<get-alarm-information/>",
    "environment": "<get-environment-information/>",
    "routing_engine": "<get-route-engine-information/>",
    "storage": "<get-system-storage/>",
    "interfaces": "<get-interface-information><terse/></get-interface-information>",
    "interfaces_detail": "<get-interface-information><detail/></get-interface-information>",
    "lldp": "<get-lldp-neighbors-information/>",
    "lacp": "<get-lacp-interface-information/>",
    "bgp_summary": "<get-bgp-summary-information/>",
    "ospf_neighbors": "<get-ospf-neighbor-information/>",
    "isis_adjacencies": "<get-isis-adjacency-information/>",
    "route_summary": "<get-route-summary-information/>",
    "vlans": "<get-vlan-information/>",
    "uptime": "<get-system-uptime-information/>",
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", help="Junos hostname or IP reachable on NETCONF")
    parser.add_argument("user", help="SSH user with read-only NETCONF access")
    parser.add_argument("--port", type=int, default=830)
    parser.add_argument("--output", type=Path, help="output directory")
    parser.add_argument(
        "--include-config", action="store_true",
        help="also export committed configuration; review secrets before sharing",
    )
    args = parser.parse_args(argv)
    try:
        from ncclient import manager
        from ncclient.xml_ import to_ele
    except ImportError:
        parser.error("ncclient is required: python3 -m pip install ncclient")

    output = args.output or Path(f"netconf-{args.host}")
    output.mkdir(parents=True, exist_ok=True)
    requests = dict(READ_ONLY_RPCS)
    if args.include_config:
        requests["committed_config"] = '<get-configuration database="committed"/>'

    with manager.connect(
        host=args.host,
        port=args.port,
        username=args.user,
        device_params={"name": "junos"},
        hostkey_verify=True,
        allow_agent=True,
        look_for_keys=True,
        timeout=30,
    ) as connection:
        (output / "capabilities.txt").write_text(
            "\n".join(str(cap) for cap in connection.server_capabilities) + "\n",
            encoding="utf-8",
        )
        for name, request in requests.items():
            try:
                reply = connection.dispatch(to_ele(request))
                # Parse before saving: a transport-level success is not proof
                # that the reply contains well-formed XML.
                ET.fromstring(reply.xml)
                (output / f"{name}.xml").write_text(reply.xml, encoding="utf-8")
                print(f"{name}: OK")
            except Exception as exc:  # noqa: BLE001 - continue with other RPCs
                (output / f"{name}.error.txt").write_text(
                    f"{type(exc).__name__}: {exc}\n", encoding="utf-8"
                )
                print(f"{name}: {type(exc).__name__}", file=sys.stderr)
    print(f"Saved to {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
