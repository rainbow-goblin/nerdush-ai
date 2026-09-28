import asyncio
from collections import defaultdict

from nerdush.config import load_settings
from nerdush.memory import RedisClients
from nerdush.topology import TopologyRepository
from nerdush.topology.projection import compact_node

CONFIG_PATH = "/opt/nerdush/bot/code/sources/config.yml"

# Caps the number of live host_card() calls -- each one queries Check_MK and
# the stored hardware document, so this is not free. Raise if you want a
# denser sample once the shape of the results looks right.
MAX_HOSTS_PER_PLATFORM = 2
MAX_HOSTS_PER_GROUP = 1
MAX_TOTAL_SAMPLES = 25


# Count states.
def _count_states(card: dict) -> dict[str, int]:
    counts = {"value": 0, "fetch": 0, "not_applicable": 0, "not_implemented": 0}

    # Produce walk for this module's workflow.
    def walk(node: object) -> None:
        if isinstance(node, dict):
            state = node.get("state")
            if state in counts:
                counts[state] += 1
                return
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(card)
    return counts


# Run the command-line entry point for this module.
async def main() -> None:
    settings = load_settings(CONFIG_PATH)
    redis = RedisClients.build(settings.redis)
    repo = TopologyRepository(redis.runtime, settings.topology)

    hosts = await repo.list_hosts(limit=500, compact=False)
    print(f"total hosts in graph: {len(hosts)}\n")

    by_platform: dict[str, list[str]] = defaultdict(list)
    by_group: dict[str, list[str]] = defaultdict(list)
    unknown_platform_names: list[str] = []
    zero_hardware_names: list[str] = []
    for node in hosts:
        compact = compact_node(node)
        name = str(node.get("name") or node.get("id") or "?")
        family = str((compact.get("platform") or {}).get("family") or "unknown")
        by_platform[family].append(name)
        groups = compact.get("management", {}).get("groups") or []
        if not groups:
            by_group["(no group)"].append(name)
        for group in groups:
            by_group[str(group)].append(name)

        # P1.4: gather_subset was widened to "all, !facter, !ohai" -- these
        # two counts are the promised remeasurement (previously 7 and 29).
        if family == "unknown":
            unknown_platform_names.append(name)
        attributes = node.get("attributes") or {}
        facts = attributes.get("facts") or {}
        if isinstance(facts, dict) and len(facts) == 0:
            zero_hardware_names.append(name)

    print("=== Fleet overview: hosts per platform family ===")
    for family, names in sorted(by_platform.items(), key=lambda kv: -len(kv[1])):
        print(f"  {family}: {len(names)} hosts")

    print("\n=== Fleet overview: hosts per Check_MK group ===")
    for group, names in sorted(by_group.items(), key=lambda kv: -len(kv[1])):
        print(f"  {group}: {len(names)} hosts")

    print("\n=== P1.4 gather_subset remeasurement ===")
    print(f"platform=unknown (was 7 before the gather_subset change): {len(unknown_platform_names)}")
    if unknown_platform_names:
        print(f"  -> {unknown_platform_names[:30]}")
    print(f"zero hardware facts (was 29 before the gather_subset change): {len(zero_hardware_names)}")
    if zero_hardware_names:
        print(f"  -> {zero_hardware_names[:30]}")

    samples: dict[str, str] = {}  # host name -> "why this host was picked"
    for family, names in by_platform.items():
        for name in names[:MAX_HOSTS_PER_PLATFORM]:
            samples.setdefault(name, f"platform={family}")
    for group, names in by_group.items():
        for name in names[:MAX_HOSTS_PER_GROUP]:
            samples.setdefault(name, f"group={group}")

    sample_items = list(samples.items())[:MAX_TOTAL_SAMPLES]
    print(
        f"\n=== Live host_card() on {len(sample_items)} representative hosts "
        f"(capped at {MAX_TOTAL_SAMPLES}) ==="
    )
    for name, reason in sample_items:
        card = await repo.host_card(name)
        if card is None:
            print(f"{name} ({reason}): NOT FOUND")
            continue
        counts = _count_states(card)
        total = sum(counts.values())
        pct_value = round(100 * counts["value"] / total, 1) if total else 0.0
        print(f"{name} ({reason}): {counts}  [{pct_value}% value]")


asyncio.run(main())
