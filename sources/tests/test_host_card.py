"""Every card branch is a value, a way to fetch it, or a stated gap."""

from nerdush.topology.card import (
    CARD_SCHEMA,
    HOST_PASSPORT_SCHEMA,
    build_host_card,
    build_host_passport,
    completeness,
    fact_name,
    passport_model_interfaces,
)


# Set up the test scenario for node.
def _node(name="node1", family="linux", **attributes):
    labels = {"cmk/os_family": family} if family else {}
    return {
        "id": f"host:{name}",
        "type": "host",
        "name": name,
        "aliases": [name, f"{name}.evogrid.internal", f"{name}.hpc.ocp4.internal"],
        "sources": ["checkmk_livestatus", "ansible_facts"],
        "attributes": {
            "canonical_name": name,
            "address": "192.0.2.10",
            "criticality": "production",
            "checkmk_labels": labels,
            "checkmk_groups": ["Storages"],
            "probes": {
                "snmp": {"available": True, "port": 161},
                "checkmk_agent": {"available": True, "port": 6556},
                "netconf": {"available": False, "port": 830},
            },
            "collection": {
                "observed_at": "2026-09-09T18:22:44Z",
                "sources": ["checkmk_livestatus"],
            },
            **attributes,
        },
    }


# Set up the test scenario for facts.
def _facts():
    return {
        "ansible_product_uuid": "db938000-fd74-11e7-8000-d85ed344ae8c",
        "ansible_memtotal_mb": 385607,
        "ansible_processor_count": 2,
        "ansible_devices": {"sda": {"serial": "DISK-1"}},
        "ansible_user_id": "root",
        "ansible_env": {"HOME": "/root"},
    }


# Set up the test scenario for services.
def _services():
    return {
        "observed_at": "2026-09-09T18:22:44Z",
        "count": 2,
        "by_state": {"0": 1, "1": 1},
        "services": [
            {
                "description": "zpool status",
                "state": 1,
                "hard_state": 1,
                "plugin_output": "dpool16: unrecoverable error on one device",
                "last_state_change": 1788979050,
            },
            {"description": "Filesystem /", "state": 0, "hard_state": 0},
        ],
    }


# Regression case: the collector prefix is dropped from branch names.
def test_the_collector_prefix_is_dropped_from_branch_names() -> None:
    assert fact_name("ansible_memtotal_mb") == "memtotal_mb"
    assert fact_name("gather_subset") == "gather_subset"


# Regression case: stored facts become value branches with their provenance.
def test_stored_facts_become_value_branches_with_their_provenance() -> None:
    card = build_host_card(_node(), facts=_facts())
    memory = card["facts"]["memtotal_mb"]
    assert memory["state"] == "value"
    assert memory["value"] == 385607
    assert memory["type"] == "int"
    assert memory["source"] == "ansible_setup"
    assert memory["confirmed_at"] == "2026-09-09T18:22:44Z"


def test_nothing_is_summarised_away() -> None:
    """A large branch is carried whole, not replaced by a counter."""
    card = build_host_card(_node(), facts=_facts())
    assert card["facts"]["devices"]["value"] == {"sda": {"serial": "DISK-1"}}


# Regression case: facts about the collecting account are kept out of the machine.
def test_facts_about_the_collecting_account_are_kept_out_of_the_machine() -> None:
    card = build_host_card(_node(), facts=_facts())
    assert "user_id" not in card["facts"]
    assert card["collection"]["excluded"]["user_id"]["state"] == "not_applicable"
    assert card["collection"]["about_the_collection"]["env"]["state"] == "value"


# Regression case: volatile values name who can answer and how fresh.
def test_volatile_values_name_who_can_answer_and_how_fresh() -> None:
    card = build_host_card(_node(), facts=_facts(), services=_services())
    pools = card["volatile"]["zfs_pools"]
    assert pools["state"] == "fetch"
    assert pools["candidates"][0]["services"] == ["zpool status"]
    assert pools["candidates"][0]["tool"] == "get_host_context"
    assert pools["collection_policy"] == "mandatory_when_requested"
    assert pools["data_path"] == "host.volatile.zfs_pools"

    cpu = card["volatile"]["cpu_utilization"]
    sources = [item["source"] for item in cpu["candidates"]]
    assert "linux_ssh" in sources, (
        "a shell host can be read live, not only via Check_MK"
    )


# Regression case: linux zfs datasets has a mandatory live collection contract.
def test_linux_zfs_datasets_has_a_mandatory_live_collection_contract() -> None:
    passport = build_host_passport(_node(), facts=_facts())
    datasets = passport["volatile"]["zfs_datasets"]
    assert datasets["state"] == "fetch"
    assert datasets["data_path"] == "zfs.datasets"
    assert datasets["collection_policy"] == "mandatory_when_requested"
    assert datasets["candidates"] == [
        {
            "source": "linux_ssh",
            "tool": "get_linux_zfs",
            "arguments": {"host": "node1", "view": "datasets"},
            "freshness_seconds": 0,
        }
    ]

    lines = passport["volatile"]["logs_system_lines"]
    assert lines["data_path"] == "logs.system.lines"
    assert lines["candidates"][0]["arguments"]["include_all"] is True
    assert lines["candidates"][0]["arguments"]["max_events"] == 100


# Regression case: model interface projection contains paths not internal collectors.
def test_model_interface_projection_contains_paths_not_internal_collectors() -> None:
    passport = build_host_passport(_node(), facts=_facts(), services=_services())

    interfaces = passport_model_interfaces(passport)

    assert interfaces["inspection"]["tool"] == "inspect_infrastructure"
    assert interfaces["inspection"]["sections"]["zfs"]["data_paths"] == [
        "zfs.datasets",
        "zfs.performance",
        "zfs.pool_properties",
        "zfs.properties",
        "zfs.snapshots",
        "zfs.summary",
    ]
    assert interfaces["topology"]["tool"] == "explore_topology"
    assert interfaces["network_probe"]["tool"] == "run_network_diagnostics"
    assert "get_linux_" not in str(interfaces)


# Regression case: a branch meaningless here says so.
def test_a_branch_meaningless_here_says_so() -> None:
    card = build_host_card(_node(family="junos"), facts={})
    assert card["identity"]["product_uuid"]["state"] == "not_applicable"
    assert "junos" in card["identity"]["product_uuid"]["reason"]


def test_a_branch_we_have_no_collector_for_says_so() -> None:
    """FreeBSD has journals; our log collector is linux only."""
    card = build_host_card(_node(family="freebsd"), facts={})
    logs = card["volatile"]["logs"]
    assert logs["state"] == "not_implemented"
    assert "freebsd" in logs["reason"]


def test_freebsd_passport_declares_five_live_zfs_views_and_flags_performance() -> None:
    """FreeBSD's OpenZFS CLI is portable for five of the six views; ARC
    stats (the sixth) still need a FreeBSD-specific sysctl source and
    parser, so that one stays an explicit not_implemented, not a silently
    wrong live-collection candidate."""
    volatile = build_host_passport(_node(family="freebsd"), facts={})["volatile"]
    zfs_branches = {
        key: branch
        for key, branch in volatile.items()
        if isinstance(branch, dict)
        and (
            str(branch.get("data_path", "")).startswith("zfs.")
            or key == "zfs_performance"
        )
    }
    assert set(zfs_branches) == {
        "zfs_summary",
        "zfs_datasets",
        "zfs_properties",
        "zfs_pool_properties",
        "zfs_snapshots",
        "zfs_performance",
    }
    for view in ("summary", "datasets", "properties", "pool_properties", "snapshots"):
        branch = zfs_branches[f"zfs_{view}"]
        assert branch["state"] == "fetch"
        assert branch["data_path"] == f"zfs.{view}"
        assert branch["candidates"] == [
            {
                "source": "linux_ssh",
                "tool": "get_linux_zfs",
                "arguments": {"host": "node1", "view": view},
                "freshness_seconds": 0,
            }
        ]
    performance = zfs_branches["zfs_performance"]
    assert performance["state"] == "not_implemented"
    assert "sysctl" in performance["reason"]


# Regression case: missing service document is a gap not a thinner card.
def test_missing_service_document_is_a_gap_not_a_thinner_card() -> None:
    card = build_host_card(_node(), facts=_facts(), services=None)
    assert card["services"]["state"] == "not_implemented"
    assert "run discovery" in card["services"]["reason"]


# Regression case: service states carry the check text when it was collected.
def test_service_states_carry_the_check_text_when_it_was_collected() -> None:
    card = build_host_card(_node(), facts=_facts(), services=_services())
    services = card["services"]
    assert services["state"] == "value"
    assert services["count"] == 2
    warning = next(
        item for item in services["value"] if item["description"] == "zpool status"
    )
    assert warning["plugin_output"]["state"] == "value"
    assert "dpool16" in warning["plugin_output"]["value"]

    quiet = next(
        item for item in services["value"] if item["description"] == "Filesystem /"
    )
    assert quiet["plugin_output"]["state"] == "not_implemented"


def test_an_alias_from_a_retired_zone_is_marked_invalid() -> None:
    """Names of a cancelled project still resolve; they are not facts."""
    card = build_host_card(_node(), facts=_facts(), retired_zones=["ocp4.internal"])
    aliases = {item["name"]: item for item in card["identity"]["aliases"]["value"]}
    assert aliases["node1.hpc.ocp4.internal"]["valid"] is False
    assert "retired zone" in aliases["node1.hpc.ocp4.internal"]["reason"]
    assert aliases["node1.evogrid.internal"]["valid"] is True


# Regression case: ssh reachability is named as unprobed.
def test_ssh_reachability_is_named_as_unprobed() -> None:
    card = build_host_card(_node(), facts=_facts())
    assert card["capabilities"]["ssh"]["state"] == "not_implemented"
    assert card["capabilities"]["snmp"]["state"] == "value"


# Regression case: completeness counts every branch and names the gaps.
def test_completeness_counts_every_branch_and_names_the_gaps() -> None:
    card = build_host_card(_node(), facts=_facts(), services=_services())
    counted = card["completeness"]
    assert counted["value"] > 0
    assert counted["fetch"] > 0
    assert counted["not_implemented"] > 0
    assert counted == completeness(card)
    assert all(
        branch.startswith(
            (
                "identity",
                "facts",
                "services",
                "volatile",
                "capabilities",
                "management",
                "collection",
            )
        )
        for branch in counted["unimplemented_branches"]
    )


# Regression case: no branch carries an empty value without a state.
def test_no_branch_carries_an_empty_value_without_a_state() -> None:
    card = build_host_card(_node(), facts=_facts(), services=_services())

    # Check the requested value.
    def check(node, path=""):
        if isinstance(node, dict):
            if "state" in node:
                assert node["state"] in {
                    "value",
                    "fetch",
                    "not_applicable",
                    "not_implemented",
                }, path
                if node["state"] != "value":
                    assert node.get("reason") or node.get("candidates"), path
                return
            for key, item in node.items():
                check(item, f"{path}.{key}")

    for section in ("identity", "facts", "services", "volatile", "capabilities"):
        check(card[section], section)


# Regression case: the schema is named and the new passport api is compatible.
def test_the_schema_is_named_and_the_new_passport_api_is_compatible() -> None:
    card = build_host_card(_node(), facts=_facts())
    passport = build_host_passport(_node(), facts=_facts())
    assert card == passport
    assert card["schema"] == CARD_SCHEMA == HOST_PASSPORT_SCHEMA == "host-card/v1"
    assert card["platform_family"] == "linux"


# Regression case: every fetch branch is a mandatory named collection contract.
def test_every_fetch_branch_is_a_mandatory_named_collection_contract() -> None:
    for family in ("linux", "junos", "pfsense"):
        passport = build_host_passport(_node(family=family), facts={})

        # Check the requested value.
        def check(node, path=""):
            if not isinstance(node, dict):
                return
            if node.get("state") == "fetch":
                assert node.get("data_path"), path
                assert node.get("collection_policy") == "mandatory_when_requested", path
                assert node.get("candidates"), path
                return
            for key, value in node.items():
                check(value, f"{path}.{key}" if path else key)

        check(passport["volatile"], "volatile")


# Regression case: linux passport declares all live zfs views.
def test_linux_passport_declares_all_live_zfs_views() -> None:
    volatile = build_host_passport(_node(), facts={})["volatile"]
    expected = {
        "summary",
        "datasets",
        "properties",
        "pool_properties",
        "snapshots",
        "performance",
    }
    assert {
        branch["data_path"].removeprefix("zfs.")
        for branch in volatile.values()
        if isinstance(branch, dict)
        and str(branch.get("data_path", "")).startswith("zfs.")
    } == expected


# Regression case: network platform passports declare runtime collectors.
def test_network_platform_passports_declare_runtime_collectors() -> None:
    junos = build_host_passport(_node(family="junos"), facts={})["volatile"]
    assert junos["network_interfaces"]["candidates"][0]["tool"] == (
        "get_junos_interfaces"
    )
    assert junos["junos_diagnostic_bgp_summary"]["data_path"] == (
        "junos.diagnostics.bgp_summary"
    )
    assert junos["junos_config_protocols"]["candidates"][0]["arguments"] == {
        "host": "node1",
        "hierarchy": "protocols",
    }

    pfsense = build_host_passport(
        _node(family="pfsense"),
        facts={},
    )["volatile"]
    assert pfsense["pfsense_config_firewall"]["data_path"] == (
        "pfsense.configuration.firewall"
    )
    assert pfsense["pfsense_config_firewall"]["candidates"][0]["tool"] == (
        "get_pfsense_config"
    )
