"""Replay the observed query/delivery failures without model or network calls."""
from copy import copy, deepcopy
import json

import pytest

from nerdush.agent.infrastructure_delivery import retained_result_delivery
from nerdush.config import DnsResolutionSettings, NetworkDiscoverySettings
from nerdush.dns_resolution import DnsResolutionService
from nerdush.infrastructure_query.collectors import FixedCollectorAdapter
from nerdush.presentation.answer import render_answer
from nerdush.telegram.paging import PendingReply
from nerdush.tool_runtime import remember_entry, tool_request_scope
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.enrichment import supplement
from nerdush.topology2.model import Fragment
from nerdush.topology2.normalization import normalize
from test_cypher import evaluate
from test_topology2_query import environment as environment
from test_infrastructure_engine import settings as settings
from test_dns_resolution import reply
from test_graph_enrichment_provenance import enrichment_pass
from test_fixed_collector_adapters import catalogue as catalogue


def test_permanent_mac_attests_identity_without_erasing_source_disagreement():
    declaration = default_catalogue().declaration
    other = normalize({"name": "eth1", "macaddress": "90:e2:ba:3a:a2:94",
        "perm_macaddress": "90:e2:ba:3a:a2:95", "master": "bond0", "module": "ixgbe", "mtu": 1500},
        "Port", declaration, source="ansible.interface").value
    primary = {"name": "eth1", "mac": "90:e2:ba:3a:a2:95"}
    conflicts = []
    result = supplement({"eth1": primary}, {"eth1": other}, conflicts)
    assert result["eth1"]["master"] == "bond0" and result["eth1"]["driver"] == "ixgbe"
    assert result["eth1"]["mtu"] == 1500 and result["eth1"]["permanent_mac"] == primary["mac"]
    assert result["eth1"]["mac"] == primary["mac"]
    assert any(c["path"] == "eth1.mac" and c["reason"] == "sources disagree" for c in conflicts)
    # A different permanent identity still cannot supplement this device.
    different = {**other, "permanent_mac": "90:e2:ba:3a:a2:96"}
    assert supplement({"eth1": primary}, {"eth1": different}, []) == {"eth1": primary}
    assert primary == {"name": "eth1", "mac": "90:e2:ba:3a:a2:95"}


def test_source_projection_and_branch_composition_retain_bond_member_fields(settings):
    declaration = default_catalogue().declaration
    enrichment = enrichment_pass(settings)
    facts = {"ansible_system": "Linux", "ansible_interfaces": ["eth1"],
        "ansible_eth1": {"macaddress": "90:e2:ba:3a:a2:94", "perm_macaddress": "90:e2:ba:3a:a2:95",
            "master": "bond0", "module": "ixgbe", "mtu": 1500, "pciid": "0000:85:00.1", "type": "ether"}}
    enrichment.add("srv", "ansible_facts", facts, declaration, "2026-10-18T18:51:22+00:00")
    for path in ("hardware.ports", "network.interfaces"):
        fragment = Fragment(asset="asset", path=path, state="ok", function=path,
            observed_at="2026-10-18T18:50:00+00:00",
            value={"eth1": {"name": "eth1", "kind": "physical", "mac": "90:e2:ba:3a:a2:95"}})
        value = enrichment.compose("srv", fragment).value["eth1"]
        assert value["master"] == "bond0" and value["mtu"] == 1500
        assert value["permanent_mac"] == "90:e2:ba:3a:a2:95"
        if path == "hardware.ports":
            assert value["driver"] == "ixgbe"


@pytest.mark.parametrize("purpose", ["list", "details"])
def test_oversized_nested_cells_preserve_native_parent_rows_and_complete_children(settings, purpose):
    observations = [{"interface": f"xe-0/0/{member}", "role": role, "synchronization": True,
        "collecting": True, "distributing": True, "receive_state": None,
        "description": "observed-state-" + str(member) + role}
        for member in range(2) for role in ("Actor", "Partner", "Protocol")]
    rows = [{"aggregate": "ae0", "states": observations}, {"aggregate": "ae2", "states": observations}]
    original = deepcopy(rows)
    draft = settings.agent.interface_standard.normalize_answer({"presentation": {
        "kind": "table", "purpose": purpose, "result_refs": ["saved"], "preserve_columns": True}})
    class Results:
        def result(self, *args, **kwargs):
            return {"rows": rows, "query_complete": True}
    answer = render_answer(draft, Results(), scope="test", settings=settings.agent.e0.presentation,
                           declaration=settings.agent.e0_declaration)
    pending = PendingReply.parse(answer, chunk_size=4000, page_rows=10, width_chars=64,
        formats=settings.telegram.message_formats, delivery_policy=settings.telegram.delivery)
    pending.rich_available = True
    pages = pending.view_pages(10)
    primary = [b for p in pages for b in (p.rich_message or {}).get("blocks", []) if b["type"] == "table"]
    assert sum(len(b["cells"]) - 1 for b in primary) == 2
    assert [b["cells"][1][0]["text"] for b in primary] == ["ae0"]
    assert pending.total == 2 and rows == original
    assert [len(t.rows) for u in pending.units for t in u.nested_tables] == [6, 6]
    disclosed = json.dumps([p.rich_message for p in pages if p.disclosure])
    assert "observed-state-1Protocol" in disclosed and "synchronization" in disclosed
    assert len(str(answer)) < 1000 and "receive_state:" not in str(answer)
    assert not answer.endswith(settings.telegram.message_formats.label("answers.unknown_note", "en"))


def test_zero_preview_describes_projection_without_losing_retained_values(settings):
    result = settings.agent.interface_standard.normalize_result({"result_ref": "saved",
        "rows": [{"interfaces": [{"name": "eth0", "addresses": ["x" * 60000]}]}],
        "columns": ["interfaces"], "query_complete": True})
    payload = json.dumps(result)
    with tool_request_scope("shape", interface_standard=settings.agent.interface_standard, chars_per_token=3) as state:
        entry = remember_entry(name="query_infrastructure", arguments={}, payload=payload,
            payload_chars=len(payload), baseline_chars=len(payload), encoding="json", visible_to_model=True)
        delivered = json.loads(retained_result_delivery(payload, entry, state, available_tokens=4000))
        assert delivered["rows"] == [] and delivered["preview"]["total_rows"] == 1
        diagnostic = next(x for x in delivered["diagnostics"] if x["code"] == "model_preview_projection_required")
        assert diagnostic["value"]["columns"]["interfaces"]["member_fields"] == ["addresses", "name"]
        assert entry.payload == payload and not entry.model_result_complete


def test_operator_ipv6_policy_excludes_ipv6_addresses_and_routes_without_coverage_errors():
    declaration = copy(default_catalogue().declaration)
    declaration.ipv6_enabled = False
    value = {"interfaces": {"eth0": {"addresses": {"192.0.2.7": {"prefix": 24},
        "fe80::1": {"prefix": 64}}}}, "routes": [
        {"destination": "192.0.2.0/24", "interface": "eth0"},
        {"destination": "fe80::/64", "interface": "eth0"}],
        "dns_servers": ["192.0.2.53", "2001:db8::53"]}
    original = deepcopy(value)
    result = normalize(value, "NetworkSection", declaration)
    assert result.value["interfaces"]["eth0"]["addresses"] == {"192.0.2.7": {"prefix": 24}}
    assert len(result.value["routes"]) == 1 and result.value["dns_servers"] == ["192.0.2.53"]
    assert not result.issues and value == original
    root = normalize({"subnets": {"2001:db8::/64": {"cidr": "2001:db8::/64"},
        "192.0.2.0/24": {"cidr": "192.0.2.0/24"}}}, "Snapshot", declaration)
    assert root.value["subnets"] == {"192.0.2.0/24": {"cidr": "192.0.2.0/24"}}
    dns = normalize({"records": [{"record_type": "A", "value": "192.0.2.7"},
        {"record_type": "AAAA", "value": "2001:db8::7"}]}, "DnsLookup", declaration)
    assert dns.value["records"] == [{"record_type": "A", "value": "192.0.2.7"}]


async def test_operator_ipv6_policy_removes_ipv6_only_acquisition_capability(settings, catalogue):
    adapter = FixedCollectorAdapter("snmp_netconf", catalogue["sources"]["snmp_netconf"],
        {"netconf": object()}, topology_settings=settings.topology,
        query_settings=settings.agent.infrastructure_query, observations=settings.agent.observations, ipv6=settings.ipv6)
    assert not adapter.supports("junos_ipv6_neighbors")
    assert await adapter.describe("junos_ipv6_neighbors") == {}
    assert adapter.supports("junos_lacp")


async def test_disabled_ipv6_never_schedules_aaaa_or_ipv6_ptr():
    calls = []
    async def transport(server, name, kind):
        calls.append((name, kind))
        return reply(name, kind, ["192.0.2.7"] if kind == "A" else ["host.example"])
    resolver = DnsResolutionService(DnsResolutionSettings(servers=["192.0.2.53"]),
        NetworkDiscoverySettings(), transport=transport, ipv6=False)
    result = await resolver.resolve(["host.example", "2001:db8::7"], bulk=True)
    assert calls and all(kind != "AAAA" and ":" not in name for name, kind in calls)
    assert all(x["complete"] for x in result["lookups"].values())
    with pytest.raises(ValueError, match="ipv6_disabled"):
        await resolver.resolve(["2001:db8::7"], mode="reverse")
    with pytest.raises(ValueError, match="dns_record_type_disabled"):
        await resolver.resolve(["host.example"], record_types=["AAAA"])


def test_unwind_predicate_keeps_all_bindings_and_matches_with_where(environment):
    direct = evaluate(environment, "UNWIND [1,2,3] AS n WHERE n>1 RETURN n")
    explicit = evaluate(environment, "UNWIND [1,2,3] AS n WITH * WHERE n>1 RETURN n")
    assert direct["rows"] == explicit["rows"] == [{"n": 2}, {"n": 3}]
