import json

import pytest

from nerdush.agent.static_topology import (
    StaticTopologyInvalid,
    build_static_topology,
    reference_topology_tool_payload,
)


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
            {"id": "edge-a-z", "from": "a", "to": "z", "relation": "member_of_network",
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
    changed_status = json.loads(json.dumps(graph))
    changed_status["nodes"][1]["attributes"]["probes"]["up"] = True
    assert build_static_topology(changed_status).sha256 == snapshot.sha256
    changed_structure = json.loads(json.dumps(graph))
    changed_structure["nodes"].append(
        {"id": "new", "type": "host", "name": "node-new"}
    )
    assert build_static_topology(changed_structure).sha256 != snapshot.sha256


def test_static_topology_refuses_dangling_edges_instead_of_dropping_them():
    graph = {
        "nodes": [{"id": "a", "type": "host", "name": "worker"}],
        "edges": [{"id": "edge-missing", "from": "a", "to": "missing", "relation": "depends_on"}],
    }
    with pytest.raises(StaticTopologyInvalid, match="dangling_edge_endpoint"):
        build_static_topology(graph)


def test_topology_tool_refs_preserve_unrepresented_evidence_and_reject_stale_graph():
    graph = {
        "generation": "a", "nodes": [
            {"id": "host-1", "type": "host", "name": "worker", "aliases": [],
             "attributes": {"address": "192.168.20.5", "probes": {"up": True}}},
            {"id": "network-1", "type": "network", "name": "NET22", "aliases": [],
             "attributes": {"cidr": "192.168.20.0/22", "observed": 37}},
        ],
        "edges": [{
            "id": "e1", "from": "host-1", "to": "network-1",
            "relation": "member_of_network", "causal": False, "directed": True,
            "evidence": [{"source": "test", "value": 37}],
        }],
    }
    snapshot = build_static_topology(graph)
    original = json.dumps(graph, ensure_ascii=False, indent=2)
    transformed = reference_topology_tool_payload(
        original, snapshot, evidence_ref="ev:test"
    )
    assert transformed is not None
    projected = json.loads(transformed)
    assert projected["static_snapshot_sha256"] == snapshot.sha256
    assert projected["evidence_ref"] == "ev:test"
    node_ref = projected["nodes"][0]
    assert node_ref["omitted_attribute_keys"] == ["address"]
    assert node_ref["extra"]["attributes"]["probes"] == {"up": True}
    assert projected["nodes"][1]["extra"]["attributes"] == {"observed": 37}
    assert projected["edges"][0]["extra"]["evidence"] == [
        {"source": "test", "value": 37}
    ]
    stale = json.dumps({**graph, "generation": "b"}, indent=2)
    assert reference_topology_tool_payload(stale, snapshot) is None
