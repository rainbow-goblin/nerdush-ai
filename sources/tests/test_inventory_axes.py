"""Permission and access method are independent axes of the inventory."""

from nerdush.discovery.inventory import (
    render_inventory,
    unclassified_hosts_from_graph,
)
from nerdush.discovery.linux_openssh import inventory_linux_targets
from nerdush.topology.access import decode_snmp_text, derive_access_method


# Set up the test scenario for node.
def _node(name, address, sources=("checkmk_livestatus",), **attributes):
    return {
        "id": f"host:{name}",
        "type": "host",
        "name": name,
        "sources": list(sources),
        "attributes": {"address": address, **attributes},
    }


# Set up the test scenario for sections.
def _sections(content):
    sections, current = {}, None
    for line in content.splitlines():
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
            sections[current] = []
        elif current and line and not line.startswith("#"):
            sections[current].append(line.split()[0])
    return sections


def test_scanner_discovery_alone_does_not_grant_permission():
    """Being answered by a scan is an observation, not a confirmation."""
    graph = {
        "generation": "test",
        "nodes": [
            _node("known", "192.0.2.1", checkmk_labels={"cmk/os_family": "linux"}),
            _node(
                "scanned",
                "192.0.2.2",
                sources=("nmap",),
                checkmk_labels={"cmk/os_family": "linux"},
            ),
        ],
    }
    sections = _sections(render_inventory(graph, {}, set()))
    assert sections["managed"] == ["known"]
    assert "scanned" not in sections.get("linux", [])


# Regression case: baseline line grants permission without checkmk.
def test_baseline_line_grants_permission_without_checkmk():
    graph = {
        "generation": "test",
        "nodes": [
            _node(
                "legacy",
                "192.0.2.3",
                sources=("nmap",),
                checkmk_labels={"cmk/os_family": "linux"},
            )
        ],
    }
    baseline = {"legacy": {"ansible_host": "192.0.2.3"}}
    sections = _sections(render_inventory(graph, baseline, set()))
    assert sections["managed"] == ["legacy"]


def test_unsupported_platform_is_listed_rather_than_dropped():
    """A machine we cannot talk to must stay visible in its own group."""
    graph = {
        "generation": "test",
        "nodes": [
            _node("win1", "192.0.2.4", checkmk_labels={"cmk/os_family": "windows"}),
            _node("bsd1", "192.0.2.5", checkmk_labels={"cmk/os_family": "freebsd"}),
        ],
    }
    sections = _sections(render_inventory(graph, {}, set()))
    assert sections["windows"] == ["win1"]
    assert sections["freebsd"] == ["bsd1"]
    assert sorted(sections["managed"]) == ["bsd1", "win1"]


# Regression case: no group is declared a child of managed.
def test_no_group_is_declared_a_child_of_managed():
    graph = {
        "generation": "test",
        "nodes": [_node("n1", "192.0.2.6", checkmk_labels={"cmk/os_family": "linux"})],
    }
    assert "[managed:children]" not in render_inventory(graph, {}, set())


# Regression case: enterprise object id decides the method over the device role.
def test_enterprise_object_id_decides_the_method_over_the_device_role():
    node = _node(
        "sw1",
        "192.0.2.7",
        checkmk_labels={"cmk/device_type": "switch"},
        probes={"snmp": {"sys_object_id": "1.3.6.1.4.1.2636.1.1.1.2.92"}},
    )
    result = derive_access_method(node)
    assert result["method"] == "junos"
    assert result["decided_by"] == "sys_object_id"


# Regression case: switch without a known vendor falls back to snmp.
def test_switch_without_a_known_vendor_falls_back_to_snmp():
    node = _node("sw2", "192.0.2.8", checkmk_labels={"cmk/device_type": "switch"})
    assert derive_access_method(node)["method"] == "snmp"


# Regression case: undecidable host is reported with what was consulted.
def test_undecidable_host_is_reported_with_what_was_consulted():
    graph = {"generation": "test", "nodes": [_node("mystery", "192.0.2.9")]}
    report = unclassified_hosts_from_graph(graph, {}, set())
    assert [entry["host"] for entry in report] == ["mystery"]
    assert "sys_object_id" in report[0]["considered"]
    assert "nmap_fingerprint" in report[0]["considered"]


def test_hex_encoded_snmp_description_is_decoded():
    """HPE Comware reports sysDescr as an escaped octet string."""
    encoded = "0x48504520436f6d77617265"
    assert decode_snmp_text(encoded) == "HPE Comware"
    assert decode_snmp_text("Juniper Networks") == "Juniper Networks"
    assert decode_snmp_text(None) == ""


def test_scan_cache_lifetimes_follow_how_fast_each_fact_decays() -> None:
    """Reachability must expire long before an expensive fingerprint does."""
    import os

    os.environ.setdefault("NERDUSH_TELEGRAM_BOT_TOKEN", "test-token")
    from nerdush.config import load_settings

    scan = load_settings("config.yml").network_discovery
    assert scan.cache_ttl_seconds <= 3600
    assert scan.cache_ttl_seconds < scan.nmap_fast_cache_ttl_seconds
    assert scan.nmap_fast_cache_ttl_seconds < scan.nmap_cache_ttl_seconds


def test_group_membership_resolves_the_connection_target() -> None:
    """Variables are declared once; other groups list names and still resolve."""
    graph = {
        "generation": "test",
        "nodes": [
            _node("nodns", "192.0.2.20", checkmk_labels={"cmk/os_family": "linux"})
        ],
    }
    content = render_inventory(graph, {}, set())
    sections = _sections(content)
    assert sections["linux"] == ["nodns"]
    assert "ansible_host=192.0.2.20" in content.split("[linux]\n", 1)[1]

    inventory = tmp_inventory(content)
    target = next(
        item for item in inventory_linux_targets(inventory) if item.name == "nodns"
    )
    assert target.host == "192.0.2.20"


# Set up the test scenario for tmp inventory.
def tmp_inventory(content: str) -> str:
    import tempfile

    handle = tempfile.NamedTemporaryFile(
        "w", suffix="-hosts", delete=False, encoding="utf-8"
    )
    handle.write(content)
    handle.close()
    return handle.name
