"""Identity anchors decide which observations belong to the same machine."""

from nerdush.topology.graph import build_canonical_graph


# Set up the test scenario for host.
def _host(graph, name):
    return next(
        node
        for node in graph["nodes"]
        if node["type"] == "host" and node["name"] == name
    )


# Set up the test scenario for hosts.
def _hosts(graph):
    return [node for node in graph["nodes"] if node["type"] == "host"]


# Set up the test scenario for checkmk.
def _checkmk(name, address, **labels):
    return {
        "name": name,
        "address": address,
        "groups": ["Storages"],
        "labels": labels or {"cmk/os_family": "linux"},
        "state": 0,
    }


# Set up the test scenario for linux facts.
def _linux_facts(uuid, mac, address, *, secondaries=()):
    return {
        "ansible_system": "Linux",
        "ansible_hostname": "reported-name",
        "ansible_product_uuid": uuid,
        "ansible_default_ipv4": {"address": address},
        "ansible_all_ipv4_addresses": [address, *secondaries],
        "ansible_interfaces": ["eth0", "virbr0", "lo"],
        "ansible_eth0": {
            "macaddress": mac,
            "pciid": "0000:03:00.0",
            "module": "ixgbe",
            "ipv4": {"address": address},
            "ipv4_secondaries": [{"address": item} for item in secondaries],
        },
        "ansible_virbr0": {"macaddress": "52:54:00:96:26:0c"},
        "ansible_lo": {"ipv4": {"address": "127.0.0.1"}},
    }


def test_observation_merges_into_its_machine_by_hardware_uuid():
    """A scanned address must fold into the Check_MK host it belongs to."""
    graph = build_canonical_graph(
        checkmk={"hosts": [_checkmk("node1", "192.168.22.165")], "services": []},
        nmap={
            "networks": [
                {
                    "network_id": "net73",
                    "hosts": [{"ip": "192.168.73.201", "hostnames": ["store.example"]}],
                }
            ]
        },
        ansible_facts={
            "node1": _linux_facts(
                "db938000-fd74-11e7", "d8:5e:d3:41:87:62", "192.168.22.165"
            ),
            "192.168.73.201": _linux_facts(
                "db938000-fd74-11e7", "d8:5e:d3:41:87:62", "192.168.73.201"
            ),
        },
    )
    assert [host["name"] for host in _hosts(graph)] == ["node1"]


def test_shared_virtual_bridge_mac_does_not_merge_distinct_machines():
    """The libvirt default bridge MAC repeats across unrelated machines."""
    graph = build_canonical_graph(
        checkmk={
            "hosts": [
                _checkmk("intkvm1", "192.168.75.213"),
                _checkmk("intkvm3", "192.168.75.212"),
            ],
            "services": [],
        },
        nmap={
            "networks": [
                {"network_id": "net75", "hosts": [{"ip": "192.168.75.99"}]},
            ]
        },
        ansible_facts={
            "intkvm1": _linux_facts(
                "4c4c4544-005a", "80:18:44:e3:9e:54", "192.168.75.213"
            ),
            "intkvm3": _linux_facts(
                "4c4c4544-0054", "9c:69:b4:60:97:88", "192.168.75.212"
            ),
        },
    )
    names = sorted(host["name"] for host in _hosts(graph))
    assert names == ["intkvm1", "intkvm3"]
    assert graph["normalization"]["unresolved_observations"]["nmap"] == 1


# Regression case: secondary addresses reach the host identity.
def test_secondary_addresses_reach_the_host_identity():
    graph = build_canonical_graph(
        checkmk={"hosts": [_checkmk("worker1-hpc", "192.168.72.1")], "services": []},
        ansible_facts={
            "worker1-hpc": _linux_facts(
                "f9b63c24",
                "08:c0:eb:15:35:ec",
                "192.168.72.1",
                secondaries=("192.168.21.1",),
            )
        },
    )
    host = _host(graph, "worker1-hpc")
    assert "192.168.21.1" in host["attributes"]["addresses"]
    assert host["attributes"]["identity"]["uuid"] == "f9b63c24"
    assert host["attributes"]["identity"]["macs"] == ["08:c0:eb:15:35:ec"]


def test_fully_qualified_fact_name_attaches_to_a_bare_host_name():
    """The index key form and the lookup form must agree."""
    graph = build_canonical_graph(
        checkmk={"hosts": [_checkmk("pgnew", "192.168.75.220")], "services": []},
        ansible_facts={
            "pgnew.evogrid.internal": _linux_facts(
                "00000000-0000-0000-0000-0025907e2002",
                "d8:5e:d3:00:00:01",
                "192.168.75.220",
            )
        },
    )
    host = _host(graph, "pgnew")
    assert host["attributes"]["identity"]["uuid"]
    assert host["attributes"]["facts"]["system"] == "Linux"


# Regression case: checkmk objects without a routable address are not hosts.
def test_checkmk_objects_without_a_routable_address_are_not_hosts():
    graph = build_canonical_graph(
        checkmk={
            "hosts": [
                _checkmk("central-backup", "0.0.0.0"),
                _checkmk("node1", "192.168.22.165"),
            ],
            "services": [],
        }
    )
    assert [host["name"] for host in _hosts(graph)] == ["node1"]
    logical = [node for node in graph["nodes"] if node["type"] == "logical_object"]
    assert [node["name"] for node in logical] == ["central-backup"]


# Regression case: junos internal fabric addresses are excluded from canonical graph.
def test_junos_internal_fabric_addresses_are_excluded_from_canonical_graph() -> None:
    graph = build_canonical_graph(
        checkmk={"hosts": [_checkmk("junos-nan-old", "192.168.22.243")], "services": []},
        ansible_facts={
            "junos-nan-old": _linux_facts(
                "f9b63c24",
                "08:c0:eb:15:35:ec",
                "192.168.22.243",
                secondaries=(
                    "128.0.0.1",
                    "128.0.0.16",
                    "128.30.2.36",
                    "127.0.0.1",
                    "::1",
                    "192.168.55.243",
                ),
            )
        },
    )
    host = _host(graph, "junos-nan-old")
    addresses = host["attributes"]["addresses"]
    assert "128.0.0.1" not in host["aliases"]
    assert "128.0.0.1" not in addresses
    assert "128.0.0.16" not in addresses
    assert "127.0.0.1" not in addresses
    assert "::1" not in addresses
    # Public 128/8 space outside the Junos internal /16 must survive.
    assert "128.30.2.36" in addresses
    assert "192.168.55.243" in addresses
