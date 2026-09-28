import asyncio
import json
from collections import defaultdict

from nerdush.config import load_settings
from nerdush.memory import RedisClients
from nerdush.topology import TopologyRepository
from nerdush.topology.projection import compact_node

CONFIG_PATH = "/opt/nerdush/bot/code/sources/config.yml"

# card.py's own exclusion sets, copied here for comparison only -- not
# re-derived, so this script cannot silently drift from the real logic.
_ACCOUNT_FACTS = {
    "ansible_effective_group_id", "ansible_effective_user_id",
    "ansible_real_group_id", "ansible_real_user_id", "ansible_user_dir",
    "ansible_user_gecos", "ansible_user_gid", "ansible_user_id",
    "ansible_user_shell", "ansible_user_uid",
    "ansible_distribution_file_parsed", "ansible_distribution_file_path",
    "ansible_distribution_file_search_string",
    "ansible_distribution_file_variety", "module_setup",
}
_COLLECTION_FACTS = {
    "ansible_env", "ansible_date_time", "gather_subset",
    "discovered_interpreter_python",
}

# Every attribute key _identity/_management/_collection in card.py actually
# reads from node["attributes"]. Anything else on the node is currently
# invisible to the card.
_CONSUMED_NODE_ATTRIBUTES = {
    "canonical_name", "display_name", "collection", "observed_at",
    "checkmk_labels", "nerdush", "aliases", "criticality", "sources",
    "unaccounted", "checkmk_groups", "probes", "facts",
}

# Every field _services() actually copies out of one Check_MK service entry.
_CONSUMED_SERVICE_FIELDS = {
    "description", "state", "hard_state", "check_command", "groups",
    "labels", "plugin_output", "last_state_change",
}
# Top-level keys of the whole services document that _services() reads.
_CONSUMED_SERVICE_DOC_KEYS = {"services", "observed_at", "by_state"}

# Top-level keys of the hardware document that host_card() reads at all
# (only "facts" -- everything else in the document is currently unused).
_CONSUMED_HARDWARE_DOC_KEYS = {"facts"}

SAMPLE_PER_PLATFORM = 2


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

    sample: list[str] = []
    for family, names in by_platform.items():
        sample.extend(names[:SAMPLE_PER_PLATFORM])

    unused_node_attrs: dict[str, set[str]] = defaultdict(set)
    unused_hardware_keys: dict[str, set[str]] = defaultdict(set)
    unused_service_doc_keys: dict[str, set[str]] = defaultdict(set)
    unused_service_entry_fields: dict[str, set[str]] = defaultdict(set)

    for host in sample:
        node = await repo.resolve_asset(host)
        if node is None:
            print(f"{host}: resolve_asset -> None, skipping")
            continue
        family = str((compact_node(node).get("platform") or {}).get("family") or "unknown")
        attrs = node.get("attributes") or {}
        for key in attrs:
            if key not in _CONSUMED_NODE_ATTRIBUTES:
                unused_node_attrs[family].add(key)

        hardware = await repo.get_hardware_inventory(host, section="all")
        if isinstance(hardware, dict):
            for key in hardware:
                if key not in _CONSUMED_HARDWARE_DOC_KEYS:
                    unused_hardware_keys[family].add(key)
            facts = hardware.get("facts")
            if isinstance(facts, dict):
                for key in facts:
                    if key in _ACCOUNT_FACTS or key in _COLLECTION_FACTS:
                        continue  # already known: card.py deliberately drops these
                    # everything else IS surfaced by _facts(); nothing to flag

        services_doc = await repo.get_host_services(host)
        if isinstance(services_doc, dict):
            for key in services_doc:
                if key not in _CONSUMED_SERVICE_DOC_KEYS:
                    unused_service_doc_keys[family].add(key)
            for entry in services_doc.get("services") or []:
                if not isinstance(entry, dict):
                    continue
                for key in entry:
                    if key not in _CONSUMED_SERVICE_FIELDS:
                        unused_service_entry_fields[family].add(key)

    # Produce report for this module's workflow.
    def report(title: str, table: dict[str, set[str]]) -> None:
        print(f"\n=== {title} ===")
        if not table:
            print("  (nothing found -- every observed key is already consumed)")
        for family, keys in sorted(table.items()):
            print(f"  {family}: {sorted(keys)}")

    print(f"Sampled {len(sample)} hosts across {len(by_platform)} platforms: {sample}")
    report("Node attributes present but never read by card.py", unused_node_attrs)
    report("Hardware-document top-level keys present but never read", unused_hardware_keys)
    report("Service-document top-level keys present but never read", unused_service_doc_keys)
    report("Per-service fields present but never copied into the card", unused_service_entry_fields)

    print("\n=== RAW JSON (paste back if asked) ===")
    print(json.dumps({
        "sample": sample,
        "unused_node_attrs": {k: sorted(v) for k, v in unused_node_attrs.items()},
        "unused_hardware_keys": {k: sorted(v) for k, v in unused_hardware_keys.items()},
        "unused_service_doc_keys": {k: sorted(v) for k, v in unused_service_doc_keys.items()},
        "unused_service_entry_fields": {k: sorted(v) for k, v in unused_service_entry_fields.items()},
    }, indent=2))


asyncio.run(main())
