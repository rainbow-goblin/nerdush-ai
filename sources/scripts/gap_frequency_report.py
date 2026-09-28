import asyncio
import json
from collections import defaultdict

from nerdush.config import load_settings
from nerdush.memory import RedisClients
from nerdush.topology import TopologyRepository
from nerdush.topology.projection import compact_node

CONFIG_PATH = "/opt/nerdush/bot/code/sources/config.yml"

# host_card() is three Redis reads per host (graph node, stored hardware
# document, stored Check_MK service snapshot) -- no live Check_MK,
# Livestatus, SSH, or Ansible calls. Cheap; no need to cap this down for a
# first try. The one real caveat is staleness, not load: a card reflects
# whatever was last written to Redis by discovery, not a live probe.
MAX_HOSTS = 500


def _named_gaps(card: dict) -> dict[str, list[str]]:
    """Full dotted path of every not_implemented/not_applicable branch."""
    gaps: dict[str, list[str]] = {"not_implemented": [], "not_applicable": []}

    # Produce walk for this module's workflow.
    def walk(node: object, path: str) -> None:
        if isinstance(node, dict):
            state = node.get("state")
            if state in gaps:
                gaps[state].append(path)
                return
            if state is not None:
                return
            for key, value in node.items():
                walk(value, f"{path}.{key}" if path else str(key))
        elif isinstance(node, list):
            for index, item in enumerate(node):
                walk(item, f"{path}[{index}]")

    for section in (
        "identity", "facts", "services", "volatile",
        "capabilities", "management", "collection",
    ):
        walk(card.get(section), section)
    return gaps


# Run the command-line entry point for this module.
async def main() -> None:
    settings = load_settings(CONFIG_PATH)
    redis = RedisClients.build(settings.redis)
    repo = TopologyRepository(redis.runtime, settings.topology)

    hosts = await repo.list_hosts(limit=500, compact=False)
    hosts = hosts[:MAX_HOSTS]
    print(f"querying host_card() for {len(hosts)} hosts...\n")

    # path -> platform family -> count of hosts with that state
    not_implemented: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    not_applicable: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    platform_totals: dict[str, int] = defaultdict(int)
    errors: list[str] = []

    for node in hosts:
        name = str(node.get("name") or node.get("id") or "?")
        compact = compact_node(node)
        family = str((compact.get("platform") or {}).get("family") or "unknown")
        platform_totals[family] += 1
        try:
            card = await repo.host_card(name)
        except Exception as exc:  # noqa: BLE001 -- reconnaissance script
            errors.append(f"{name}: {exc!r}")
            continue
        if card is None:
            errors.append(f"{name}: host_card returned None")
            continue
        gaps = _named_gaps(card)
        for path in gaps["not_implemented"]:
            not_implemented[path][family] += 1
        for path in gaps["not_applicable"]:
            not_applicable[path][family] += 1

    print("=== Hosts queried per platform family ===")
    for family, count in sorted(platform_totals.items(), key=lambda kv: -kv[1]):
        print(f"  {family}: {count}")

    if errors:
        print(f"\n=== {len(errors)} hosts errored or were not found ===")
        for line in errors[:20]:
            print(f"  {line}")

    # Produce report for this module's workflow.
    def report(title: str, table: dict[str, dict[str, int]]) -> None:
        print(f"\n=== {title} -- branch path -> {{platform: host count}} ===")
        rows = sorted(
            table.items(), key=lambda kv: -sum(kv[1].values())
        )
        for path, by_family in rows:
            total = sum(by_family.values())
            print(f"  {path}  (total {total})  {dict(by_family)}")

    report("not_implemented", not_implemented)
    report("not_applicable", not_applicable)

    # Also dump raw JSON at the end -- paste the whole block back if you
    # want a precise re-analysis rather than the printed summary above.
    print("\n=== RAW JSON (paste this back if asked) ===")
    print(
        json.dumps(
            {
                "platform_totals": platform_totals,
                "not_implemented": {k: dict(v) for k, v in not_implemented.items()},
                "not_applicable": {k: dict(v) for k, v in not_applicable.items()},
                "errors": errors,
            },
            indent=2,
        )
    )


asyncio.run(main())
