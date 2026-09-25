import json

import pytest

from nerdush.agent.static_topology import StaticTopologyInvalid, build_static_topology


def test_static_topology_preserves_complete_graph_and_stable_attributes():
    graph = {
        "generation": "a",
        "nodes": [
            {
                "id": "z", "type": "network", "name": "NET22", "aliases": [],
                "attributes": {"cidr": "192.168.20.0/22"},
            },
            {
                "id": "a", "type": "host", "name": "worker", "aliases": ["w"],
                "attributes": {
                    "address": "192.168.20.5", "probes": {"up": False},
                },
            },
        ],
        "edges": [
            {"from": "a", "to": "z", "relation": "member_of_network",
             "causal": False, "directed": True},
        ],
    }
    snapshot = build_static_topology(graph)
    payload = json.loads(snapshot.text.split("\n", 1)[1])
    assert snapshot.node_count == len(graph["nodes"])
    assert snapshot.edge_count == len(graph["edges"])
    assert payload["edges"] == [[0, 1, "member_of_network", False, True]]
    assert payload["nodes"][0][-1] == {"address": "192.168.20.5"}
    assert payload["nodes"][1][-1] == {"cidr": "192.168.20.0/22"}
    assert build_static_topology({**graph, "nodes": graph["nodes"][::-1]}).sha256 == snapshot.sha256


def test_static_topology_refuses_dangling_edges_instead_of_dropping_them():
    graph = {
        "nodes": [{"id": "a", "type": "host", "name": "worker"}],
        "edges": [{"from": "a", "to": "missing", "relation": "depends_on"}],
    }
    with pytest.raises(StaticTopologyInvalid, match="dangling_edge_endpoint"):
        build_static_topology(graph)
