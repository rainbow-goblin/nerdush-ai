from copy import deepcopy

from nerdush.topology.export import (
    project_host_detail,
    project_l2,
    project_overview,
    render_dot,
    select_view,
)


# Set up the test scenario for graph.
def _graph():
    nodes = [
        {
            "id": "host:a",
            "type": "host",
            "name": "a",
            "attributes": {"address": "192.0.2.10"},
            "sources": ["checkmk_livestatus"],
        },
        {
            "id": "host:b",
            "type": "host",
            "name": "b",
            "attributes": {"address": "192.0.2.11"},
            "sources": ["checkmk_livestatus"],
        },
        {
            "id": "host:c",
            "type": "host",
            "name": "c",
            "attributes": {"address": "198.51.100.10"},
            "sources": ["checkmk_livestatus"],
        },
        {
            "id": "interface:a1",
            "type": "interface",
            "name": "xe-0/0/1",
            "attributes": {"owner": "host:a"},
            "sources": ["openssh_netconf"],
        },
        {
            "id": "interface:a2",
            "type": "interface",
            "name": "xe-0/0/2",
            "attributes": {"owner": "host:a"},
            "sources": ["openssh_netconf"],
        },
        {
            "id": "interface:b1",
            "type": "interface",
            "name": "eno1",
            "attributes": {"owner": "host:b"},
            "sources": ["ansible_facts"],
        },
        {
            "id": "interface:idle",
            "type": "interface",
            "name": "lo",
            "attributes": {"owner": "host:a"},
            "sources": ["ansible_facts"],
        },
        {
            "id": "external:x",
            "type": "external",
            "name": "unknown-switch",
            "attributes": {},
            "sources": ["nvdct_lldp"],
        },
        {
            "id": "service:ssh",
            "type": "service",
            "name": "ssh",
            "attributes": {"service_kind": "network_endpoint"},
            "sources": ["nmap"],
        },
    ]
    edges = [
        {
            "id": f"part:{name}",
            "relation": "part_of",
            "from": f"interface:{name}",
            "to": "host:a" if name == "idle" else f"host:{name[0]}",
            "directed": True,
            "sources": ["ansible_facts"],
        }
        for name in ("a1", "a2", "b1", "idle")
    ]
    edges.extend(
        [
            {
                "id": "l2:1",
                "relation": "connected_to",
                "from": "interface:a1",
                "to": "interface:b1",
                "directed": False,
                "sources": ["openssh_netconf"],
                "attributes": {"local_interface": "xe-0/0/1"},
            },
            {
                "id": "l2:2",
                "relation": "connected_to",
                "from": "interface:a2",
                "to": "interface:b1",
                "directed": False,
                "sources": ["nvdct_lldp"],
                "attributes": {"metadata": {"large": "discarded"}},
            },
            {
                "id": "l2:external",
                "relation": "connected_to",
                "from": "host:a",
                "to": "external:x",
                "directed": False,
                "sources": ["nvdct_lldp"],
            },
            {
                "id": "parent:1",
                "relation": "reachability_parent",
                "from": "host:c",
                "to": "host:b",
                "directed": True,
                "sources": ["checkmk_livestatus"],
            },
            {
                "id": "run:ssh",
                "relation": "runs_on",
                "from": "service:ssh",
                "to": "host:a",
                "directed": True,
                "causal": True,
                "sources": ["nmap"],
            },
        ]
    )
    return {
        "generation": "test-generation",
        "summary": {"nodes": len(nodes), "edges": len(edges)},
        "nodes": nodes,
        "edges": edges,
    }


NETWORKS = [{"id": "TEST", "name": "Test net", "cidr": "192.0.2.0/24"}]


# Regression case: overview collapses ports without mutating canonical graph.
def test_overview_collapses_ports_without_mutating_canonical_graph():
    graph = _graph()
    original = deepcopy(graph)

    overview = project_overview(graph, network_groups=NETWORKS)

    assert {node["id"] for node in overview["nodes"]} == {
        "host:a",
        "host:b",
        "host:c",
    }
    link = next(
        edge
        for edge in overview["edges"]
        if edge["relation"] == "connected_to"
    )
    assert link["attributes"]["links_count"] == 2
    assert link["sources"] == ["nvdct_lldp", "openssh_netconf"]
    assert overview["summary"] == {
        "nodes": 3,
        "edges": 2,
        "hosts": 3,
        "interfaces": 0,
        "services": 0,
        "external": 0,
    }
    host_a = next(node for node in overview["nodes"] if node["id"] == "host:a")
    assert host_a["attributes"]["visual_group"] == "Test net"
    assert graph == original


# Regression case: overview optionally includes external and isolated assets.
def test_overview_optionally_includes_external_and_isolated_assets():
    graph = _graph()
    graph["nodes"].append(
        {
            "id": "host:isolated",
            "type": "host",
            "name": "isolated",
            "attributes": {"address": "203.0.113.9"},
        }
    )

    overview = project_overview(
        graph,
        include_external=True,
        include_isolated=True,
        network_groups=NETWORKS,
    )

    node_ids = {node["id"] for node in overview["nodes"]}
    assert "external:x" in node_ids
    assert "host:isolated" in node_ids
    assert any(
        "external:x" in {edge["from"], edge["to"]}
        for edge in overview["edges"]
    )


# Regression case: l2 keeps only participating interfaces and owners.
def test_l2_keeps_only_participating_interfaces_and_owners():
    l2 = project_l2(_graph())
    node_ids = {node["id"] for node in l2["nodes"]}

    assert node_ids == {
        "host:a",
        "host:b",
        "interface:a1",
        "interface:a2",
        "interface:b1",
        "external:x",
    }
    assert {edge["relation"] for edge in l2["edges"]} == {
        "part_of",
        "connected_to",
    }
    assert select_view(_graph(), "network", include_external=True)["view"] == "l2"


# Regression case: host detail is bounded and port aware.
def test_host_detail_is_bounded_and_port_aware():
    detail = project_host_detail(_graph(), "host:a", depth=1)
    node_ids = {node["id"] for node in detail["nodes"]}

    assert {"host:a", "host:b", "external:x", "interface:a1"} <= node_ids
    assert "host:c" not in node_ids
    root = next(node for node in detail["nodes"] if node["id"] == "host:a")
    assert root["attributes"]["visual_root"] is True


# Regression case: dot uses clusters tooltips and compact link counts.
def test_dot_uses_clusters_tooltips_and_compact_link_counts():
    dot = render_dot(project_overview(_graph(), network_groups=NETWORKS))

    assert "subgraph cluster_" in dot
    assert 'label="Test net"' in dot
    assert 'label="×2"' in dot
    assert "connected_to" in dot
    assert 'label="connected_to"' not in dot
    assert "interface:a1" not in dot
