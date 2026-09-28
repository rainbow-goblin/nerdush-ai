import hashlib
import json

import pytest
from nerdush.agent.context_broker import ContextPacker
from nerdush.agent.static_model_view import (
    project_static_model_view,
    restore_static_model_view,
)
from nerdush.agent.static_topology import (
    StaticTopologyInvalid,
    build_static_topology,
)
from nerdush.tool_serialization import serialize_tool_result


# Regression case: static topology preserves complete graph and stable attributes.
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
    assert payload["counts"] == {
        "nodes": 2, "edges": 1,
        "node_types": {"host": 1, "network": 1},
        "edge_relations": {"member_of_network": 1},
    }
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


# Regression case: static topology refuses dangling edges instead of dropping them.
def test_static_topology_refuses_dangling_edges_instead_of_dropping_them():
    graph = {
        "nodes": [{"id": "a", "type": "host", "name": "worker"}],
        "edges": [{"id": "edge-missing", "from": "a", "to": "missing", "relation": "depends_on"}],
    }
    with pytest.raises(StaticTopologyInvalid, match="dangling_edge_endpoint"):
        build_static_topology(graph)


# Regression case: topology tool refs preserve unrepresented evidence and reject stale
# graph.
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
    transformed = project_static_model_view(
        original, snapshot, evidence_ref="ev:test"
    )
    assert transformed is not None
    projected = json.loads(transformed.text)
    assert projected["static_snapshot_sha256"] == snapshot.sha256
    assert projected["evidence_ref"] == "ev:test"
    assert restore_static_model_view(transformed.text, snapshot) == graph
    node_ref = projected["data"]["nodes"][0]
    assert node_ref["omitted_paths"] == [["attributes", "address"]]
    assert node_ref["rest"]["attributes"]["probes"] == {"up": True}
    assert projected["data"]["nodes"][1]["rest"]["attributes"] == {"observed": 37}
    assert projected["data"]["edges"][0]["rest"]["evidence"] == [
        {"source": "test", "value": 37}
    ]
    stale = json.dumps({**graph, "generation": "b"}, indent=2)
    assert project_static_model_view(stale, snapshot) is None


# Regression case: any json tool view and prefetch are reversible and raw can be
# requested.
def test_any_json_tool_view_and_prefetch_are_reversible_and_raw_can_be_requested():
    nodes = [
        {
            "id": f"host-{i}", "type": "host", "name": f"worker{i}",
            "aliases": [], "attributes": {
                "address": f"10.0.0.{i}",
                "addresses": [f"10.0.0.{i}"] * 10,
                "probes": {"up": i % 2 == 0},
            },
        }
        for i in range(1, 20)
    ]
    snapshot = build_static_topology({"generation": "g1", "nodes": nodes, "edges": []})
    original = {"generation": "g1", "nodes": nodes, "observed": {"latency": 41}}
    payload = json.dumps(original, ensure_ascii=False)
    for tool in ("get_host_context", "get_hardware_inventory", "get_topology_subgraph"):
        projection = project_static_model_view(payload, snapshot, evidence_ref="ev:1")
        assert projection is not None
        assert projection.node_refs == len(nodes)
        assert len(projection.text) < len(payload)
        assert restore_static_model_view(projection.text, snapshot) == original

        entry = {
            "evidence_id": "E1", "evidence_ref": "ev:1", "source": "monitoring",
            "name": tool, "target": "worker1", "status": "ok",
            "fetched_at": 1.0, "fresh_until": 2.0,
            "payload": payload,
            "payload_hash": hashlib.sha256(payload.encode()).hexdigest(),
                "visible_to_model": True,
                "evidence_kind": "model_view",
        }
        packer = ContextPacker(part_tokens=128)
        projected = packer.pack(iter([entry]), budget_tokens=1800, static_snapshot=snapshot)
        assert projected.loaded_refs == ("ev:1:view",)
        assert not projected.pending_refs
        assert projected.manifest.items[0].model_view_loaded
        assert projected.manifest.items[0].payload_hash == entry["payload_hash"]
        assert entry["payload"] == payload

        repeated = packer.pack(
            iter([entry]), budget_tokens=1800, static_snapshot=snapshot,
            already_loaded=projected.loaded_refs,
        )
        assert repeated.loaded_refs == ("ev:1:view",)
        assert projection.text not in repeated.text

        raw = packer.pack(
            iter([entry]), budget_tokens=1800, static_snapshot=snapshot,
            require_raw=True,
        )
        assert not raw.manifest.items[0].model_view_loaded
        assert "ev:1:view" not in raw.loaded_refs
        assert raw.loaded_refs[0] == "ev:1:part:1"
        assert raw.pending_refs  # Full original remains addressable by exact parts.

    stale_entry = {**entry, "payload": payload.replace('"g1"', '"g2"')}
    stale_entry["payload_hash"] = hashlib.sha256(stale_entry["payload"].encode()).hexdigest()
    stale = ContextPacker().pack([stale_entry], budget_tokens=1800, static_snapshot=snapshot)
    assert not stale.manifest.items[0].model_view_loaded

    compact = serialize_tool_result(original, mode="compact")
    assert compact.encoding == "table-v1"
    compact_view = project_static_model_view(compact.payload, snapshot)
    assert compact_view is not None
    assert restore_static_model_view(compact_view.text, snapshot) == json.loads(compact.payload)
