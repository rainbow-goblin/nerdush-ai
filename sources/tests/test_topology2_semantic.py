"""Generation-local semantic views must derive domain facts without duplicating graph storage."""
from copy import copy

from nerdush.config import Topology2QuerySettings
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.class_factory import from_mapping
from nerdush.topology2.cypher_graph import GraphSchema, GraphView
from nerdush.topology2.merge import reindex
from nerdush.topology2.model import Snapshot
from nerdush.topology2.query_language import execute
from nerdush.topology2.query_schema import QuerySchema
from nerdush.topology2.repository import ResidentGraph, Topology2Repository
from nerdush.topology2.query_common import WorkBudget


def asset(index):
    return f"asset:sha256:{index:064x}"


def host(index, name, **extra):
    value = {
        "asset": asset(index), "name": name, "identity_anchor": "product_uuid",
        "platform": "linux", "machine_type": "physical", "criticality": "unknown",
    }
    value.update(extra)
    return value


def semantic_graph():
    hosts = {
        asset(1): host(1, "root-switch", device_type="switch"),
        asset(2): host(2, "pve1", aliases=["pve1.evogrid.internal"], device_type="server",
            checkmk_address="192.168.55.24",
            checkmk_groups=["KVM_servers"], checkmk_parents=["root-switch"],
            hardware={
                "server": {"vendor": "Giga Computing", "model": "R272-Z34-00"},
                "memory": {"usable_bytes": 1023, "modules": {
                    "DIMM0": {"size_bytes": 64}, "DIMM1": {"size_bytes": 64},
                }},
                "ports": {"tap101i0": {"name": "tap101i0", "kind": "virtual", "lldp_neighbors": [
                    {"system": "worker20-hpc", "port": "ens18"},
                ]}},
                "gpus": {
                    "0000:01:00.0": {"pci_address": "0000:01:00.0", "vendor": "NVIDIA", "vendor_id": "10de", "model": "RTX 5000 Ada"},
                    "0000:02:00.0": {"pci_address": "0000:02:00.0", "vendor": "ASPEED", "vendor_id": "1a03", "model": "ASPEED Graphics Family"},
                },
            },
            storage={"mounts": {
                "/cpb": {"kind": "nfs", "source": "cpb-stor.evogrid.internal:/cpbclouds/cpb", "source_path": "/cpbclouds/cpb"},
            }},
            services={
                "Storage Pool rpool": {"kind": "check_mk-zpool", "source": "checkmk", "checkmk_description": "Storage Pool rpool"},
                "MD Softraid md0": {"kind": "check_mk-md", "source": "checkmk", "checkmk_description": "MD Softraid md0"},
            }),
        asset(3): host(3, "worker20-hpc", machine_type="virtual", device_type="vm", checkmk_parents=["pve1"],
            storage={"mounts": {
                "/cpb": {"kind": "nfs", "source": "cpb-store.evogene.secure:/cpbclouds/cpb", "source_path": "/cpbclouds/cpb"},
            }}),
        asset(4): host(4, "node3", device_type="storage", os={"product": "Debian GNU/Linux 13 (trixie)", "version": "13"},
            services={
                "NFS export /cpbclouds/agplenus": {"kind": "check_mk-nfs_exports", "source": "checkmk", "checkmk_description": "NFS export /cpbclouds/agplenus"},
                "zpool status": {"kind": "check_mk-zpool", "source": "checkmk", "checkmk_description": "zpool status"},
            }),
    }
    snapshot = from_mapping(Snapshot, {"hosts": hosts, "subnets": {
        "192.168.52.0/22": {"cidr": "192.168.52.0/22", "declaration": "configured"},
        "192.168.55.0/24": {"cidr": "192.168.55.0/24", "declaration": "configured"},
    }})
    reindex(snapshot)
    return snapshot


def test_semantic_indexes_keep_exact_nfs_storage_gpu_and_placement_meanings():
    graph = semantic_graph()
    semantic = graph.indexes.semantic
    assert semantic.nfs_clients_by_authority["cpb-stor.evogrid.internal"] == ("pve1",)
    assert semantic.nfs_clients_by_authority["cpb-store.evogene.secure"] == ("worker20-hpc",)
    assert semantic.nfs_exporters_by_path["/cpbclouds/agplenus"] == ("node3",)
    assert semantic.zfs_hosts == ("node3", "pve1")
    assert semantic.md_raid_hosts == ("pve1",)
    assert semantic.placements_by_guest["worker20-hpc"] == ("pve1",)
    assert semantic.descendants_by_parent["root-switch"] == ("pve1", "worker20-hpc")
    assert semantic.hosts_by_vendor["gigabyte"] == ("pve1",)
    profile = semantic.view.hosts["pve1"]
    assert (profile.installed_memory_bytes, profile.compute_gpus, profile.bmc_displays) == (128, 1, 1)
    assert semantic.aliases["pve1.evogrid.internal"] == "pve1"
    assert semantic.view.subnets["pve1"].cidr == "192.168.55.0/24"
    link = next(iter(semantic.view.links.values()))
    assert (link.local_host, link.local_port, link.remote_host, link.resolved) == (
        "pve1", "tap101i0", "worker20-hpc", True,
    )


def test_semantic_view_is_queryable_but_not_serialized_as_canonical_storage():
    graph = semantic_graph()
    schema = QuerySchema(default_catalogue())
    result = execute(graph, "GET semantic.storage\nColumns: host kind name\nOrderBy: host", schema,
                     Topology2QuerySettings())
    assert {tuple(row.values()) for row in result["rows"]} == {
        ("node3", "zfs", "unknown"), ("pve1", "mdraid", "md0"), ("pve1", "zfs", "rpool"),
    }
    assert "semantic" not in graph.__dataclass_fields__


def test_semantic_bundle_is_rebuilt_atomically_with_generation_indexes():
    graph = semantic_graph()
    pinned = copy(graph)
    graph.hosts = {key: value for key, value in graph.hosts.items() if key != asset(3)}
    reindex(graph)
    assert "worker20-hpc" not in graph.indexes.semantic.view.hosts
    assert pinned.indexes.semantic.placements_by_guest["worker20-hpc"] == ("pve1",)


def test_repository_exposes_exact_semantic_lookups():
    graph = semantic_graph()
    repository = Topology2Repository(type("Reader", (), {"catalogue": default_catalogue()})())
    repository._resident = ResidentGraph(graph, "semantic-generation", "2026-10-14T00:00:00Z")
    assert repository.nfs_clients("cpb-stor.evogrid.internal") == ("pve1",)
    assert repository.nfs_clients("cpb-stor") == ()
    assert repository.nfs_exporters("/cpbclouds/agplenus") == ("node3",)
    assert repository.descendants("root-switch") == ("pve1", "worker20-hpc")
    assert repository.placements("worker20-hpc") == ("pve1",)
    assert repository.semantic_host("PVE1.EVOGRID.INTERNAL").host == "pve1"
    assert repository.links("worker20-hpc")[0].local_port == "tap101i0"
    assert repository.subnet("pve1").cidr == "192.168.55.0/24"


def test_cypher_label_scan_consumes_the_generation_semantic_index():
    graph = semantic_graph()
    settings = Topology2QuerySettings()
    view = GraphView(graph, GraphSchema(QuerySchema(default_catalogue())), WorkBudget(settings))
    rows = view.scan("SemanticStorageFact")
    assert {(row.value.host, row.value.kind, row.value.name) for row in rows} == {
        ("node3", "zfs", "unknown"), ("pve1", "mdraid", "md0"), ("pve1", "zfs", "rpool"),
    }
    assert view.metrics["label_access"]["SemanticStorageFact"] == "semantic_index"
    assert all(row.host is graph.hosts[row.host.asset] for row in rows)
