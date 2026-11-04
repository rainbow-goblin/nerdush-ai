"""Reproduce the human-visible failures from the 1.1.42 acceptance run."""
from copy import deepcopy

import pytest
from pydantic import PrivateAttr

from nerdush.topology2.query_common import QueryError
from test_agent_service import Models, ScriptedModel
from test_presentation_profiles import draft_for, render, runtime as runtime  # noqa: PLC0414


def custom(agent, graph, rows, primary, details=(), *, metadata=None, requested=(), **options):
    draft, ref = draft_for(agent, graph, rows, "custom", {}, column_semantics=metadata or {})
    selection = draft.presentation.result_profiles[ref]
    column = agent.standard.models["Column"]
    selection.reason = "The requested projection has no matching named profile."
    selection.columns = [column(key=key, label=key) for key in primary]
    selection.details = [column(key=key, label=key) for key in details]
    selection.requested_fields = list(requested)
    for key, value in options.items():
        setattr(selection, key, value)
    return draft, ref


@pytest.mark.asyncio
async def test_real_model_loop_repairs_missing_layout_before_delivery(runtime):
    class RepairModel(ScriptedModel):
        _finals: int = PrivateAttr(default=0)

        def _final_message(self, draft):
            self._finals += 1
            draft = deepcopy(draft)
            if self._finals > 1:
                ref = draft["presentation"]["result_refs"][0]
                draft["presentation"]["result_profiles"] = {ref: {
                    "profile": "physical_servers", "owner": "host",
                    "bindings": {"F0015": "host", "F0020": "ram"}}}
            return super()._final_message(draft)

    agent, _, _, _ = runtime
    model = RepairModel(query=True)
    agent.models = Models(model)
    answer = await agent.respond("telegram:feedback", "Show host RAM", request_id="feedback-layout")
    assert model._finals == 2 and len(model._seen) == 3
    assert answer.tables[0].rows == 3
    assert answer.tables[0].headers == ("Server", "RAM")


@pytest.mark.asyncio
async def test_unprofiled_manual_columns_are_rejected_at_finalization(runtime):
    agent, _, _, graph = runtime
    draft, ref = draft_for(agent, graph, [{"nic": "eno1", "admin": "up"}], "server_adapters", {"F0010": "nic"})
    draft.presentation.result_profiles = {}
    draft.presentation.columns = [agent.standard.models["Column"](key="nic", label="NIC")]
    with pytest.raises(QueryError, match="presentation_profile_required"):
        await agent.infrastructure_service.finalize_answer(draft, scope="profiles")
    assert graph.result(ref, scope="profiles")["rows"][0]["admin"] == "up"


def test_custom_layout_has_no_implicit_details_and_uses_canonical_visibility(runtime):
    agent, _, _, graph = runtime
    rows = [{"nic": "eno1", "speed": 10000, "admin": "up", "pci": "0000:3e:00.0",
             "seen": "2026-10-26T12:00:00Z", "driver": "ixgbe", "raw": {"ignored": "evidence"}}]
    metadata = {"admin": {"kind": "Interface", "field": "admin_status"},
                "pci": {"kind": "Gpu", "field": "pci_address"},
                "seen": {"kind": "DnsRecord", "field": "observed_at"}}
    draft, ref = custom(agent, graph, rows, ["nic", "speed", "admin", "pci", "seen"],
                        ["driver"], metadata=metadata, requested=["pci"])
    answer = render(agent, graph, draft)
    assert answer.tables[0].headers == ("nic", "speed", "pci")
    assert answer.tables[0].detail_headers == ("driver",)
    assert "0000:3e" in answer and "2026-10-26" not in answer and "ignored" not in answer
    draft.presentation.result_profiles[ref].requested_fields = ["admin", "seen", "pci"]
    answer = render(agent, graph, draft)
    assert answer.tables[0].headers == ("nic", "speed", "admin", "pci", "seen")
    assert "0000:3e" in answer
    assert graph.result(ref, scope="profiles")["rows"] == rows
    draft.presentation.result_profiles[ref].reason = ""
    with pytest.raises(QueryError, match="custom_profile_requires_reason"):
        render(agent, graph, draft)


def test_pci_requires_explicit_interest_while_internal_ids_remain_hidden(runtime):
    agent, _, _, graph = runtime
    draft, ref = draft_for(agent, graph, [{"gpu": "A100", "slot": "0000:02:00.0", 'device_id': 'internal-id'}],
        "physical_gpus", {"F0401": "gpu", "F0402": "slot", 'F0403': 'device_id'}, requested=["F0402", 'F0403'])
    answer = render(agent, graph, draft)
    assert answer.tables[0].headers == ("GPU", 'PCI')
    assert not answer.tables[0].detail_headers and "0000:02" in answer and 'internal-id' not in answer
    draft.presentation.result_profiles[ref].requested_fields = []
    answer = render(agent, graph, draft)
    assert answer.tables[0].headers == ('GPU',) and '0000:02' not in answer


def test_standalone_metadata_facts_require_explicit_interest_even_in_diagnosis(runtime):
    agent, _, _, graph = runtime
    rows = [{"seen": "2026-10-26T12:00:00Z", "pci": "0000:02:00.0"}]
    draft, ref = custom(agent, graph, rows, ["seen"], metadata={
        "seen": {"kind": "DnsLookup", "field": "observed_at"},
        "pci": {"kind": "Gpu", "field": "pci_address"}}, requested=["seen"])
    draft.presentation.include_rows = False
    draft.presentation.purpose = "diagnosis"
    draft.content = agent.standard.models["AnswerContent"](facts=[
        {"label": "Seen", "result_ref": ref, "key": "rows.0.seen"},
        {"label": "PCI", "result_ref": ref, "key": "rows.0.pci", "requested": True}])
    assert "2026-10-26" not in render(agent, graph, draft)
    draft.content.facts[0].requested = True
    answer = render(agent, graph, draft)
    assert "2026-10-26" in answer and "0000:02" in answer


def test_declared_aliases_deduplicate_only_equal_values_within_the_same_rows(runtime):
    agent, _, _, graph = runtime
    rows = [{"host": "alpha", "a": 64, "b": 64}, {"host": "beta", "a": 32, "b": 32}]
    metadata = {"a": {"kind": "Cpu", "field": "vcpus", "object_scope": "same-ordered-owners"},
                "b": {"kind": "Cpu", "field": "logical_cpu_count", "object_scope": "same-ordered-owners"}}
    draft, ref = custom(agent, graph, rows, ["host", "a"], ["b"], metadata=metadata)
    answer = render(agent, graph, draft)
    assert answer.tables[0].rows == 2 and answer.tables[0].headers == ("host", "a")
    assert answer.tables[0].detail_headers == ()
    facts = [{"label": key, "result_ref": ref, "key": "rows.0." + key} for key in ("a", "b")]
    draft.content = agent.standard.models["AnswerContent"](facts=facts)
    draft.presentation.include_rows = False
    assert render(agent, graph, draft).count("64") == 1
    # Equal aliases on different hosts must not merge their facts.
    draft.content.facts.append(agent.standard.models["AnswerFact"](
        label="beta", result_ref=ref, key="rows.1.a"))
    assert "32" in render(agent, graph, draft)
    rows[1]["b"] = 33
    changed, _ = custom(agent, graph, rows, ["host", "a"], ["b"], metadata=metadata)
    assert render(agent, graph, changed).tables[0].detail_headers == ("b",)


def test_disk_bus_is_not_medium_and_mounts_cannot_leak_into_disk_details(runtime):
    agent, _, _, graph = runtime
    rows = [{"host": "alpha", "disk": "sda", "model": "ST16000", "bus": "SAS", "medium": "hdd",
             "size": 16_000_000_000_000, "mounts": ["/data"], "pool": ["zpool:tank"]}]
    metadata = {"bus": {"kind": "Disk", "field": "bus"}, "medium": {"kind": "Disk", "field": "type"},
                "mounts": {"kind": "Disk", "field": "mount_points"}}
    draft, ref = draft_for(agent, graph, rows, "disks", {"F0094": "disk", "F0095": "model",
        "F0096": "size", "F0097": "bus", "F0679": "pool"}, column_semantics=metadata)
    draft.presentation.result_profiles[ref].owner = "host"
    answer = render(agent, graph, draft)
    assert "Device" in answer.tables[0].headers and "Bus" in answer.tables[0].headers
    assert "SAS" in answer and "zpool:tank" in answer and "/data" not in answer
    draft.presentation.result_profiles[ref].bindings["F0097"] = "medium"
    with pytest.raises(QueryError, match="profile_field_source_mismatch:F0097"):
        render(agent, graph, draft)
    free, _ = custom(agent, graph, rows, ["disk"], ["mounts"], metadata=metadata, requested=["mounts"])
    assert not render(agent, graph, free).tables[0].detail_headers


@pytest.mark.asyncio
async def test_ptr_row_grain_requires_grouping_but_preserves_all_resolver_evidence(runtime):
    agent, _, _, graph = runtime
    rows = [{"target": f"192.0.2.{i}", "resolver": f"198.51.100.{j}", "value": f"node{i}.example"}
            for i in range(1, 10) for j in range(1, 5)]
    draft, ref = draft_for(agent, graph, rows, "ptr", {"F0521": "target", "F0522": "value"})
    with pytest.raises(QueryError, match="profile_row_identity_not_unique:ptr"):
        await agent.infrastructure_service.finalize_answer(draft, scope="profiles")
    grouped = await agent.infrastructure_service.query(
        f"CALL topology.result('{ref}') YIELD row RETURN row.target AS ip,collect(DISTINCT row.value) AS names ORDER BY ip",
        scope="profiles")
    assert grouped.get("execution_status") != "failed", grouped
    selected = graph.result(grouped["result_ref"], scope="profiles")
    assert len(selected["rows"]) == 9 and selected["facts"]["selected_rows"] == 9
    assert len(graph.result(ref, scope="profiles")["rows"]) == 36
    selection = draft.presentation.result_profiles.pop(ref)
    selection.bindings = {"F0521": "ip", "F0522": "names"}
    draft.presentation.result_refs = [grouped["result_ref"]]
    draft.presentation.result_profiles = {grouped["result_ref"]: selection}
    answer = render(agent, graph, await agent.infrastructure_service.finalize_answer(draft, scope="profiles"))
    assert answer.tables[0].rows == 9 and answer.tables[0].headers == ("IP", "PTR")


def test_lacp_roles_are_paired_without_dropping_differing_states(runtime):
    agent, _, _, graph = runtime
    raw = [{"aggregate": "ae0", "port": f"xe-0/0/{i}", "role": role}
           for i in range(4) for role in ("Actor", "Partner", "Protocol")]
    bad, ref = draft_for(agent, graph, raw, "lacp_members", {"F0587": "aggregate", "F0588": "port"})
    with pytest.raises(QueryError, match="profile_row_identity_not_unique:lacp_members"):
        render(agent, graph, bad)
    assert len(graph.result(ref, scope="profiles")["rows"]) == 12
    paired = [{"aggregate": "ae0", "port": f"xe-0/0/{i}", "actor": ["active"],
               "partner": ["passive"], "rx": ["Current"], "mux": ["Collecting distributing"]} for i in range(4)]
    draft, ref = draft_for(agent, graph, paired, "lacp_members", {"F0587": "aggregate", "F0588": "port",
        "F0688": "actor", "F0689": "partner", "F0595": "rx", "F0597": "mux"},
        requested=["F0688", "F0689", "F0595", "F0597"])
    answer = render(agent, graph, draft)
    assert answer.tables[0].rows == 4 and "active" in answer and "passive" in answer
    assert not answer.tables[0].detail_headers and "interface:" not in answer


def test_dns_settings_keep_host_and_ip_first_without_duplicate_locator_or_implicit_metadata(runtime):
    agent, _, _, graph = runtime
    rows = [{"host": "node1", "ip": "192.168.75.155", "other_ip": "192.168.75.155",
             "dns": ["192.168.75.251"], "search": ["ocp4.internal"], "complete": True}]
    metadata = {"ip": {"kind": "Host", "field": "checkmk_address", "object_scope": "node1"},
                "other_ip": {"kind": "Host", "field": "reported_checkmk_address", "object_scope": "node1"}}
    draft, _ = draft_for(agent, graph, rows, "dns_settings", {"F0137": "host", "F0678": "ip",
        "F0138": "search", "F0139": "dns"}, column_semantics=metadata)
    answer = render(agent, graph, draft)
    assert answer.tables[0].headers == ("Host", "IP address")
    assert answer.tables[0].detail_headers == ("Search", "DNS")
    assert answer.count("192.168.75.155") == 1 and "complete" not in answer
    free, _ = custom(agent, graph, rows, ["host", "ip"], ["other_ip"], metadata=metadata)
    assert render(agent, graph, free).tables[0].detail_headers == ()


def test_filesystems_have_one_row_per_mount_with_type_locality_and_source(runtime):
    agent, _, _, graph = runtime
    rows = [{"host": "alpha", "mount": "/", "fs": "ext4", "locality": "local", "source": "/dev/md0p1"},
            {"host": "alpha", "mount": "/data", "fs": "zfs", "locality": "local", "source": "tank/data"},
            {"host": "alpha", "mount": "/remote", "fs": "nfs4", "locality": "remote", "source": "nas:/data"}]
    metadata = {"mount": {"kind": "Filesystem", "field": "name"},
                "fs": {"kind": "Filesystem", "field": "filesystem"},
                "locality": {"kind": "Filesystem", "field": "locality"},
                "source": {"kind": "Filesystem", "field": "device"}}
    draft, ref = draft_for(agent, graph, rows, "filesystems", {"F0108": "mount", "F0680": "fs",
        "F0681": "locality", "F0682": "source"}, column_semantics=metadata)
    draft.presentation.result_profiles[ref].owner = "host"
    answer = render(agent, graph, draft)
    assert answer.tables[0].headers == ("Host", "Mount", "FS", "Local/Remote", "Device/Source")
    assert answer.tables[0].rows == 3 and "tank/data" in answer and "nas:/data" in answer
    assert not answer.tables[0].detail_headers


@pytest.mark.asyncio
async def test_network_dns_namespace_is_typed_and_visible_without_becoming_host_search_data(runtime):
    from nerdush.config import NetworkDiscoveryNetworkSettings
    from nerdush.topology2.records import Subnet

    agent, _, _, graph = runtime
    network = NetworkDiscoveryNetworkSettings(id="NET8", cidr="192.168.8.0/22",
        dns_domains=["EVO.CORP.", "evo.corp"], dns_servers=["192.168.114.1"])
    assert network.dns_domains == ["evo.corp"]
    graph.repository._resident.snapshot.subnets[network.cidr] = Subnet(
        cidr=network.cidr, declaration="configured", dns_servers=network.dns_servers, dns_domains=network.dns_domains)
    report = await agent.infrastructure_service.query(
        "MATCH (n:Subnet) RETURN n.cidr AS cidr,n.dns_domains AS domains,n.dns_servers AS servers", scope="profiles")
    assert report.get("execution_status") != "failed", report
    rows = graph.result(report["result_ref"], scope="profiles")["rows"]
    assert rows == [{"cidr": "192.168.8.0/22", "domains": ["evo.corp"], "servers": ["192.168.114.1"]}]
