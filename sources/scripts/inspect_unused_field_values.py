import asyncio
import json
from collections import defaultdict

from nerdush.config import load_settings
from nerdush.memory import RedisClients
from nerdush.topology import TopologyRepository
from nerdush.topology.projection import compact_node

CONFIG_PATH = "/opt/nerdush/bot/code/sources/config.yml"

# The specific keys the previous audit found unused and whose actual
# content is worth seeing, not just their name. host_name/display_name and
# document-provenance keys (schema/generation/observed_at/source/count/
# collector_host(s)) are deliberately excluded here -- already understood
# as either redundant with what the card computes itself, or plain
# document metadata rather than host data.
NODE_ATTR_KEYS_TO_INSPECT = (
    "address", "addresses", "macs", "nmap", "identity",
    "inventory_counts", "ansible", "pfsense",
)
HARDWARE_DOC_KEYS_TO_INSPECT = ("summary",)


# Produce preview for this module's workflow.
def _preview(value: object, limit: int = 800) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + f"... ({len(text)} chars total)"


# Run the command-line entry point for this module.
async def main() -> None:
    settings = load_settings(CONFIG_PATH)
    redis = RedisClients.build(settings.redis)
    repo = TopologyRepository(redis.runtime, settings.topology)

    all_hosts = await repo.list_hosts(limit=500, compact=False)
    by_platform: dict[str, list[str]] = defaultdict(list)
    for node in all_hosts:
        family = str((compact_node(node).get("platform") or {}).get("family") or "unknown")
        by_platform[family].append(str(node.get("name") or node.get("id") or "?"))

    # One host per platform is enough -- we already know these keys exist
    # everywhere from the previous audit; the question now is what's inside.
    sample = [names[0] for names in by_platform.values() if names]

    for host in sample:
        node = await repo.resolve_asset(host)
        if node is None:
            continue
        attrs = node.get("attributes") or {}
        family = str((compact_node(node).get("platform") or {}).get("family") or "unknown")
        print(f"\n{'=' * 60}\n{host} ({family})\n{'=' * 60}")
        for key in NODE_ATTR_KEYS_TO_INSPECT:
            if key in attrs:
                print(f"  attributes.{key}: {_preview(attrs[key])}")

        hardware = await repo.get_hardware_inventory(host, section="all")
        if isinstance(hardware, dict):
            for key in HARDWARE_DOC_KEYS_TO_INSPECT:
                if key in hardware:
                    print(f"  hardware_document.{key}: {_preview(hardware[key])}")


asyncio.run(main())
