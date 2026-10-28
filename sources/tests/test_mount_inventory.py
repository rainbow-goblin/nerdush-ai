"""Check actual mount acquisition, normalized ownership and human table fields."""
from copy import deepcopy

from nerdush.topology2.build import build
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.dump import as_tree
from nerdush.topology2.enrichment import EnrichmentPass
from nerdush.topology2.mount_inventory import filesystem_rows, parse_mountinfo
from nerdush.topology2.enrichment_projection import project
from nerdush.topology2.records import Host, from_mapping, to_mapping
from test_ansible_gpu_inventory import collect
from test_graph_enrichment import CAPTURED, UUID, facts, raw
from test_graph_enrichment import settings as settings, standard as standard  # noqa: PLC0414


MOUNTS = r"""20 1 9:0 / / rw,relatime - ext4 /dev/md0p1 rw
21 20 0:40 / /data rw - zfs tank/data rw,xattr
22 20 0:41 / /remote\040data rw - nfs4 nas.example:/exports/data rw,vers=4.2
23 20 0:42 / /proc rw - proc proc rw
"""


def test_snapshot_mounts_are_identified_without_deleting_evidence(standard):
    rows=filesystem_rows([],parse_mountinfo(MOUNTS+'24 20 0:44 / /snap rw - zfs tank/data@daily rw\n'))
    assert len(rows)==5 and rows[-1]['is_snapshot'] is True
    branches=project('ansible_facts',{'ansible_mounted_filesystems':rows},standard,
        default_catalogue().declaration,platform='linux',observed_at=CAPTURED)
    branch=next(b for b in branches if b.path=='storage.filesystems')
    assert branch.value['/snap']['is_snapshot'] is True
    assert branch.value['/data']['is_snapshot'] is False


def test_real_yaml_filesystem_recipe_excludes_snapshots_but_keeps_canonical_rows(standard,settings):
    import yaml
    from pathlib import Path
    from nerdush.config import Topology2QuerySettings
    from nerdush.topology2.cypher_graph import GraphSchema, GraphView
    from nerdush.topology2.cypher_parser import parse
    from nerdush.topology2.cypher_runtime import Executor, Validator
    from nerdush.topology2.query_common import WorkBudget
    from test_ansible_gpu_inventory import snapshot
    rows=filesystem_rows([],parse_mountinfo(MOUNTS+'24 20 0:44 / /snap rw - zfs tank/data@daily rw\n'))
    graph=snapshot(standard,settings,{'ansible_mounted_filesystems':rows})
    guide=yaml.safe_load((Path(__file__).parents[1]/'YAML/prompts/e0_contract.yml').read_text())['query_guides']['filesystem_query_patterns']
    query=guide.split('Mounted filesystem rows: ',1)[1].split('. Locality',1)[0]
    limits=Topology2QuerySettings()
    schema=GraphSchema(default_catalogue().declaration)
    statement=parse(query,limits)
    Validator(schema,{'host':'srv'},{}).validate(statement)
    runner=Executor(GraphView(graph,schema,WorkBudget(limits)),{'host':'srv'})
    result=runner.result(runner.run(statement))['rows']
    assert len(result)==4 and '/snap' not in [row['mount'] for row in result]
    assert len(next(iter(graph.hosts.values())).storage.filesystems)==5


def test_repeated_mount_paths_and_unknown_locality_do_not_lose_observations(standard):
    rows = parse_mountinfo(MOUNTS + "24 20 0:44 / /data rw - futurefs other-device rw\n")
    branches = project("ansible_facts", {"ansible_mounted_filesystems": rows}, standard,
        default_catalogue().declaration, platform="linux", observed_at=CAPTURED)
    branch = next(item for item in branches if item.path == "storage.filesystems")
    assert len(branch.value) == 5 and not branch.issues
    repeated = [item for item in branch.value.values() if item["name"] == "/data"]
    assert {item["device"] for item in repeated} == {"tank/data", "other-device"}
    assert next(item for item in repeated if item["filesystem"] == "futurefs")["locality"] == "unknown"


def test_mountinfo_retains_zfs_remote_and_virtual_sources_without_options_or_guessing():
    rows = parse_mountinfo(MOUNTS + "malformed\n")
    assert len(rows) == 4
    assert rows[0] == {"mount": "/", "device": "/dev/md0p1", "fstype": "ext4", "mounted": True}
    assert rows[1]["device"] == "tank/data"
    assert rows[2]["mount"] == "/remote data" and rows[2]["device"] == "nas.example:/exports/data"
    assert rows[3]["fstype"] == "proc"
    assert "vers" not in str(rows) and "rw" not in str(rows)


def test_setup_capacity_attaches_only_to_the_same_mount_device_and_filesystem():
    setup = [{"mount": "/", "device": "/dev/md0p1", "fstype": "ext4", "size_total": 12345},
             {"mount": "/data", "device": "/dev/old", "fstype": "xfs", "size_total": 999}]
    original = deepcopy(setup)
    result = filesystem_rows(setup, parse_mountinfo(MOUNTS))
    assert result[0]["size_total"] == 12345 and "size_total" not in result[1]
    assert setup == original
    assert filesystem_rows(setup)[0]["mounted"] is True


def test_mountinfo_runner_events_produce_a_separate_typed_filesystem_branch(monkeypatch, standard, settings):
    payload, captured, complete = collect(monkeypatch, standard, settings,
        setup_mounts=[{"mount": "/", "device": "/dev/md0p1", "fstype": "ext4", "size_total": 12345}],
        mount_result={"stdout": MOUNTS, "rc": 0}, reverse=True)
    assert complete and len(payload["ansible_mounted_filesystems"]) == 4
    assert payload.get("_branch_complete", {}).get("storage.filesystems", True)
    enrichment = EnrichmentPass(standard, settings.enrichment)
    enrichment.add("srv", "ansible_facts", payload, default_catalogue().declaration, captured)
    snapshot = build(raw(), enrichment=enrichment)
    host = next(iter(snapshot.hosts.values()))
    fs = host.storage.filesystems
    assert len(fs) == 4 and fs["/"].device == "/dev/md0p1" and fs["/"].size_bytes == 12345
    assert fs["/data"].filesystem == "zfs" and fs["/data"].locality == "local"
    assert fs["/remote data"].locality == "remote" and fs["/remote data"].mounted is True
    assert fs["/proc"].filesystem == "proc"
    assert host.storage.system_disk.device == "/dev/md0p1"
    # Acquisition never duplicates a filesystem path onto every physical disk.
    assert all(not disk.mount_points for disk in host.hardware.disks.values())
    encoded = as_tree(snapshot, compact=True)["root"]["hosts"][host.asset]
    restored = from_mapping(Host, encoded)
    assert to_mapping(restored, compact=True) == encoded


def test_missing_mountinfo_retains_setup_evidence_and_marks_only_filesystem_coverage(monkeypatch, standard, settings):
    setup = [{"mount": "/", "device": "/dev/sda1", "fstype": "ext4"}]
    payload, _, complete = collect(monkeypatch, standard, settings, setup_mounts=setup,
                                   mount_result={"rc": 1, "stderr": "unavailable"})
    assert complete and payload["ansible_mounts"] == setup
    assert payload["ansible_mounted_filesystems"] == [{**setup[0], "mounted": True}]
    assert payload["_branch_complete"]["storage.filesystems"] is False
    assert payload["_branch_complete"]["hardware.gpus"] is True


def test_setup_mounts_on_non_linux_hosts_need_no_linux_proc_read(monkeypatch, standard, settings):
    payload, _, complete = collect(monkeypatch, standard, settings, system="FreeBSD",
        include_pci=False, setup_mounts=[{"mount": "/", "device": "zroot/ROOT/default", "fstype": "zfs"}])
    assert complete and payload["ansible_mounted_filesystems"][0]["device"] == "zroot/ROOT/default"
    assert "storage.filesystems" not in payload.get("_branch_complete", {})


def test_existing_remote_mount_paths_stay_compatible_with_filesystem_observations(standard, settings):
    value = facts(UUID)
    mount = {"mount": "/nfs", "device": "nas:/export/data", "fstype": "nfs4"}
    value["ansible_mounts"] = [mount]
    value["ansible_mounted_filesystems"] = [{**mount, "mounted": True}]
    enrichment = EnrichmentPass(standard, settings.enrichment)
    enrichment.add("srv", "ansible_facts", value, default_catalogue().declaration, CAPTURED)
    host = next(iter(build(raw(), enrichment=enrichment).hosts.values()))
    compact = to_mapping(host, compact=True)
    assert host.storage.mounts["/nfs"].source == host.storage.filesystems["/nfs"].device == "nas:/export/data"
    assert host.storage.mounts["/nfs"].source_path == "/export/data"
    restored = from_mapping(Host, compact)
    assert restored.storage.mounts["/nfs"].source == "nas:/export/data"
    assert restored.storage.filesystems["/nfs"].device == "nas:/export/data"
