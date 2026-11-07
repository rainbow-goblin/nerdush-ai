"""DNS transport, cross-view evidence, TTLs and graph identity without external DNS."""
import asyncio
from copy import deepcopy
from datetime import datetime
from dataclasses import replace
import json
import time

import dns.message
import dns.name
import dns.rdataclass
import dns.resolver
import dns.rrset
import pytest

from nerdush.agent.dns_tool import register_dns_tool
from nerdush.agent.topology2_tool import graph_scope
from nerdush.config import DnsResolutionSettings, NetworkDiscoverySettings, ToolLoggingSettings
from nerdush.dns_resolution import DnsResolutionService, consistent_forward, normalize_target, iso_time, retained_report
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.dns_enrichment import enrich, discover, fstab_references
from nerdush.topology2.dump import as_tree
from nerdush.topology2.merge import reindex
from nerdush.topology2.repository import ResidentGraph, Topology2Repository
from test_graph_enrichment_provenance import engine, origins, settings as settings
from test_topology2_semantic import semantic_graph, asset


def policy(**changes):
    return DnsResolutionSettings(servers=["192.0.2.53", "192.0.2.54"], **changes)


def reply(name, kind, values=(), *, canonical=None, ttl=120):
    owner = canonical or name
    rows = [{"owner": name, "record_type": "CNAME", "value": owner,
             "ttl_seconds": ttl, "expires_at": iso_time(time.time() + ttl)}] if canonical else []
    rows += [{"owner": owner, "record_type": kind, "value": value,
              "ttl_seconds": ttl, "expires_at": iso_time(time.time() + ttl)} for value in values]
    return {"status": "ok" if values else "no_answer", "canonical_name": owner,
            "addresses": list(values) if kind in {"A", "AAAA"} else [],
            "records": rows, "expires_at": iso_time(time.time() + ttl)}


class Transport:
    def __init__(self):
        self.calls = []
        self.overrides = {}
    async def __call__(self, server, name, kind):
        self.calls.append((server, name, kind))
        if (server, name, kind) in self.overrides:
            value = self.overrides[server, name, kind]
            if isinstance(value, Exception):
                raise value
            return deepcopy(value)
        aliases = {"cpb-stor.evogrid.internal", "cpb-store.evogene.secure", "node3.evogrid.internal"}
        if name in aliases and kind == "A":
            return reply(name, kind, ["192.168.55.167"],
                         canonical="node3.evogrid.internal" if name != "node3.evogrid.internal" else None, ttl=45)
        if name == "192.168.55.167" and kind == "PTR":
            return reply(name, kind, ["node3.evogrid.internal"], ttl=60)
        return reply(name, kind)


def service(transport=None, **changes):
    return DnsResolutionService(policy(**changes), NetworkDiscoverySettings(), transport=transport or Transport())


def test_ipv4_only_forward_completeness_does_not_require_disabled_aaaa():
    servers = ["192.0.2.53", "192.0.2.54"]
    item = {"complete": True, "conflict": False, "views": {"A": {server: ["192.0.2.1"] for server in servers}}}
    assert consistent_forward(item, servers, ("A",))
    assert not consistent_forward(item, servers)
    assert not consistent_forward({**item, "conflict": True}, servers, ("A",))
    assert not consistent_forward({**item, "views": {"A": {servers[0]: ["192.0.2.1"]}}}, servers, ("A",))


async def test_ipv4_ptr_negative_forward_confirmation_is_known_without_aaaa():
    transport = Transport()
    for server in policy().servers:
        transport.overrides[server, "192.0.2.10", "PTR"] = reply("192.0.2.10", "PTR", ["wrong.example"])
        transport.overrides[server, "wrong.example", "A"] = reply("wrong.example", "A", ["192.0.2.11"])
    resolver = DnsResolutionService(policy(max_cross_depth=3), NetworkDiscoverySettings(), transport=transport, ipv6=False)
    result = await resolver.resolve(["192.0.2.10"])
    ptrs = [record for lookup in result["lookups"].values() for record in lookup["records"] if record["record_type"] == "PTR"]
    assert ptrs and all(record["forward_confirmed"] is False for record in ptrs)
    assert not any(kind == "AAAA" for _, _, kind in transport.calls)
    metadata = retained_report(result)["column_semantics"]
    assert metadata["ttl_seconds"]["kind"] == "DnsRecord"
    assert metadata["observed_at"]["kind"] == "DnsLookup"


@pytest.mark.parametrize("value,expected", [("Name.Example.", "name.example"),
    ("2001:0db8::10", "2001:db8::10"), ("_ldap._tcp.example", "_ldap._tcp.example"),
    ("münchen.example", "xn--mnchen-3ya.example")])
def test_target_normalization(value, expected):
    assert normalize_target(value) == expected


@pytest.mark.parametrize("value", ["host;reboot", "a b.example", "0.0.0.0", "::", "127.0.0.1", "1.2.3.999", "a..example", "https://host.example/a"])
def test_invalid_names_and_non_host_addresses_are_not_questions(value):
    with pytest.raises(ValueError):
        normalize_target(value)


async def test_explicit_servers_are_inherited_without_system_or_public_fallback():
    networks = NetworkDiscoverySettings(nmap_dns_servers=["192.0.2.55"], networks=[
        {"id": "one", "cidr": "192.0.2.0/24", "dns_servers": ["192.0.2.53"]},
        {"id": "two", "cidr": "198.51.100.0/24", "dns_servers": None},
        {"id": "three", "cidr": "203.0.113.0/24", "dns_servers": []}])
    resolver = DnsResolutionService(DnsResolutionSettings(), networks)
    assert resolver.servers == ("192.0.2.53", "192.0.2.55")
    assert service().servers == ("192.0.2.53", "192.0.2.54")
    empty = DnsResolutionService(DnsResolutionSettings(), NetworkDiscoverySettings())
    with pytest.raises(ValueError, match="dns_servers_not_configured"):
        await empty.resolve(["host.example"])


async def test_cross_resolution_preserves_cnames_and_confirms_ptr_per_resolver():
    transport = Transport()
    result = await service(transport).resolve(["cpb-stor.evogrid.internal"])
    assert result["complete"]
    assert result["names"]["cpb-stor.evogrid.internal"]["addresses"] == ["192.168.55.167"]
    ptrs = [r for lookup in result["lookups"].values() for r in lookup["records"] if r["record_type"] == "PTR"]
    assert len(ptrs) == 2 and all(r["forward_confirmed"] for r in ptrs)
    assert any(r["record_type"] == "CNAME" for lookup in result["lookups"].values() for r in lookup["records"])
    assert len(transport.calls) == len(set(transport.calls))


async def test_dnspython_adapter_keeps_cname_ttl_and_uses_exact_resolver_without_search(monkeypatch):
    seen = []
    class Resolver:
        def __init__(self, *, configure):
            assert configure is False
        async def resolve(self, qname, kind, **options):
            assert options == {"search": False, "raise_on_no_answer": False}
            qname = dns.name.from_text(qname) if isinstance(qname, str) else qname
            seen.append((tuple(self.nameservers), qname.to_text(), kind))
            response = dns.message.make_response(dns.message.make_query(qname, kind))
            if kind == "A":
                response.answer.extend([dns.rrset.from_text(qname, 7, "IN", "CNAME", "host.example."),
                    dns.rrset.from_text("host.example.", 120, "IN", "A", "192.0.2.10")])
            elif kind == "PTR":
                response.answer.append(dns.rrset.from_text(qname, 15, "IN", "PTR", "host.example."))
            return dns.resolver.Answer(qname, dns.rdatatype.from_text(kind), dns.rdataclass.IN,
                                       dns.message.from_wire(response.to_wire()))
    monkeypatch.setattr("dns.asyncresolver.Resolver", Resolver)
    resolver = DnsResolutionService(policy(), NetworkDiscoverySettings())
    result = await resolver._lookup("192.0.2.53", "alias.example", "A", False)
    lookup = result[1]
    assert lookup["addresses"] == ["192.0.2.10"] and lookup["canonical_name"] == "host.example"
    assert datetime.fromisoformat(lookup["expires_at"]).timestamp() <= time.time() + 7
    await resolver._lookup("192.0.2.54", "2001:db8::10", "PTR", False)
    assert seen[0] == (("192.0.2.53",), "alias.example.", "A")
    assert seen[1][0] == ("192.0.2.54",) and seen[1][1].endswith("ip6.arpa.")


async def test_negative_soa_ttl_and_protocol_failure_remain_distinct():
    name = dns.name.from_text("missing.example.")
    negative = dns.message.make_response(dns.message.make_query(name, "A"))
    negative.set_rcode(dns.rcode.NXDOMAIN)
    negative.authority.append(dns.rrset.from_text("example.", 300, "IN", "SOA", "ns.example. hostmaster.example. 1 2 3 4 5"))
    transport = Transport()
    transport.overrides["192.0.2.53", "missing.example", "A"] = dns.resolver.NXDOMAIN(qnames=[name], responses={name: negative})
    failure = dns.message.make_response(dns.message.make_query(name, "A"))
    failure.set_rcode(dns.rcode.SERVFAIL)
    transport.overrides["192.0.2.54", "missing.example", "A"] = dns.resolver.NoNameservers(
        request=dns.message.make_query(name, "A"), errors=[("192.0.2.54", False, 53, "SERVFAIL", failure)])
    resolver = service(transport)
    result = await resolver.resolve(["missing.example"], mode="forward", record_types=["A"])
    by_server = {row["resolver"]: row for row in result["lookups"].values()}
    assert by_server["192.0.2.53"]["complete"] and by_server["192.0.2.53"]["status"] == "nxdomain"
    assert datetime.fromisoformat(by_server["192.0.2.53"]["expires_at"]).timestamp() <= time.time() + 5
    assert by_server["192.0.2.54"]["status"] == "servfail" and not result["complete"]


async def test_split_dns_and_failed_reverse_confirmation_are_not_alias_equivalence():
    transport = Transport()
    transport.overrides["192.0.2.54", "node3.evogrid.internal", "A"] = reply("node3.evogrid.internal", "A", ["192.168.55.24"])
    result = await service(transport).resolve(["192.168.55.167"])
    assert result["names"]["node3.evogrid.internal"]["conflict"]
    checks = {lookup["resolver"]: lookup["records"][0]["forward_confirmed"]
              for lookup in result["lookups"].values() if lookup["record_type"] == "PTR" and lookup["query_name"] == "192.168.55.167"}
    assert checks == {"192.0.2.53": True, "192.0.2.54": False}


async def test_cache_keeps_original_capture_and_force_refresh_requeries():
    transport = Transport()
    resolver = service(transport)
    first = await resolver.resolve(["node3.evogrid.internal"], mode="forward")
    calls = len(transport.calls)
    second = await resolver.resolve(["node3.evogrid.internal"], mode="forward")
    assert len(transport.calls) == calls
    assert all(value["cached"] for value in second["lookups"].values())
    assert {k: v["observed_at"] for k, v in first["lookups"].items()} == {k: v["observed_at"] for k, v in second["lookups"].items()}
    await resolver.resolve(["node3.evogrid.internal"], mode="forward", force_refresh=True)
    assert len(transport.calls) == calls * 2
    report = retained_report(second)
    assert all(value["acquisition"] == "cache" for value in report["observations"]["groups"].values())
    assert all(value["freshness_max_age_seconds"] > 0 for value in report["observations"]["groups"].values())


async def test_query_and_deadline_limits_return_explicit_partial_evidence():
    limited = await service(max_queries_per_call=1).resolve(["node3.evogrid.internal"])
    assert not limited["complete"] and "dns_query_limit" in limited["issues"]
    assert len(limited["lookups"]) == 1
    async def slow(*args):
        await asyncio.sleep(5)
    timed = await service(slow, request_timeout_seconds=0.02).resolve(["node3.evogrid.internal"])
    assert not timed["complete"] and timed["issues"] == ["dns_operation_timeout"]


def graph():
    snapshot = semantic_graph()
    snapshot.hosts[asset(4)].checkmk_address = "192.168.55.167"
    reindex(snapshot)
    return snapshot


async def test_split_negative_view_preserves_known_address_names_without_identity_aliases():
    from nerdush.topology2.records import Interface, from_mapping
    from nerdush.topology2.dns_enrichment import fresh_names
    snapshot,transport=graph(),Transport()
    name='cpb-stor.evogrid.internal'
    negative=reply(name,'A')
    negative['status']='nxdomain'
    transport.overrides['192.0.2.54',name,'A']=negative
    host=snapshot.hosts[asset(4)]
    host.network=replace(host.network,interfaces={'eno1':from_mapping(Interface,{
        'name':'eno1','addresses':{'192.168.55.167':{'prefix':22,'dns_names':[]}}})})
    reindex(snapshot)
    before=set(snapshot.hosts)
    await enrich(snapshot,service(transport),default_catalogue().declaration)
    host=snapshot.hosts[asset(4)]
    assert set(snapshot.hosts)==before
    assert snapshot.dns_resolutions[name].status=='conflict'
    assert host.dns_names[name].resolution_status=='conflict'
    assert name in host.network.interfaces['eno1'].addresses['192.168.55.167'].dns_names
    assert name not in fresh_names(host) and name not in snapshot.by_name
    assert {v.status for v in snapshot.dns_lookups.values() if v.query_name==name and v.record_type=='A'}=={'ok','nxdomain'}


async def test_short_cache_ttl_does_not_expire_an_independent_positive_binding(monkeypatch):
    from nerdush.topology2.dns_enrichment import fresh_names
    snapshot,transport=graph(),Transport()
    name='node3.evogrid.internal'
    start=time.time()
    transport.overrides['192.0.2.53',name,'A']=reply(name,'A',['192.168.55.167'],ttl=5)
    transport.overrides['192.0.2.54',name,'A']=reply(name,'A',['192.168.55.167'],ttl=120)
    await enrich(snapshot,service(transport),default_catalogue().declaration)
    host=snapshot.hosts[asset(4)]
    assert datetime.fromisoformat(host.dns_names[name].expires_at).timestamp()>start+100
    monkeypatch.setattr('nerdush.topology2.dns_enrichment.time.time',lambda:start+10)
    assert name in fresh_names(host)


def test_binding_ttl_still_requires_current_support_for_each_distinct_address():
    from types import SimpleNamespace
    from nerdush.topology2.dns_enrichment import binding_expiry
    now=time.time()
    lookups=[SimpleNamespace(addresses=['192.0.2.1'],expires_at=iso_time(now+10)),
        SimpleNamespace(addresses=['192.0.2.1'],expires_at=iso_time(now+120)),
        SimpleNamespace(addresses=['192.0.2.2'],expires_at=iso_time(now+30))]
    expiry=binding_expiry(lookups,['192.0.2.1','192.0.2.2'])
    assert abs(datetime.fromisoformat(expiry).timestamp()-(now+30))<0.01


async def test_indirect_mount_aliases_belong_to_server_not_reporting_client(settings):
    snapshot = graph()
    before = set(snapshot.hosts)
    await enrich(snapshot, service(), default_catalogue().declaration)
    assert set(snapshot.hosts) == before
    assert "cpb-stor.evogrid.internal" in snapshot.hosts[asset(4)].dns_names
    assert "cpb-stor.evogrid.internal" not in snapshot.hosts[asset(2)].dns_names
    assert snapshot.hosts[asset(2)].storage.mounts["/cpb"].source_host == "node3"
    assert snapshot.hosts[asset(3)].storage.mounts["/cpb"].source_host == "node3"
    assert snapshot.by_reference["cpb-store.evogene.secure"] == {asset(4)}
    assert snapshot.dns_resolutions["cpb-stor.evogrid.internal"].references[0].host_name == "pve1"
    dumped = as_tree(snapshot)["root"]
    assert dumped["dns_lookups"] and dumped["dns_resolutions"]
    assert "dns_names" not in default_catalogue().declaration.kinds["SourcePatch"]["fields"]
    query = engine(settings, snapshot)
    result = await query.query("MATCH (d:DnsLookup) WHERE d.query_name='cpb-stor.evogrid.internal' RETURN d.records AS records", scope="provenance")
    retained = query.result(result["result_ref"], scope="provenance")
    observed = [origin for n in range(len(retained["rows"])) for origin in origins(retained, n, "records")]
    assert observed and all(origin.source == "dns" and origin.source_observed_at for origin in observed)


async def test_unresolved_mount_identity_is_not_counted_as_a_known_distinct_host(settings):
    query = engine(settings, graph())
    result = await query.query("MATCH (m:SemanticNfsMount) RETURN m.resolved_server_host AS server", scope="unknown-server")
    assert result["rows"] and all(row["server"] in (None, "") for row in result["rows"])
    assert result["facts"]["known"]["server"] == 0
    assert result["facts"]["distinct"]["server"] == 0
    assert result["coverage"]["field_counts"]["server"]["known"] == 0


@pytest.mark.parametrize("condition", ["shared_ip", "multiple_hosts", "unknown_address", "split_view"])
async def test_ambiguous_and_conflicting_dns_never_merges_or_assigns_host_aliases(condition):
    snapshot, transport = graph(), Transport()
    if condition == "shared_ip":
        snapshot.hosts[asset(2)].checkmk_address = "192.168.55.167"
    else:
        values = {"multiple_hosts": ["192.168.55.167", "192.168.55.24"],
                  "unknown_address": ["192.168.55.167", "203.0.113.200"],
                  "split_view": ["192.168.55.24"]}[condition]
        for server in (["192.0.2.54"] if condition == "split_view" else ["192.0.2.53", "192.0.2.54"]):
            transport.overrides[server, "cpb-stor.evogrid.internal", "A"] = reply("cpb-stor.evogrid.internal", "A", values)
    reindex(snapshot)
    assets = set(snapshot.hosts)
    await enrich(snapshot, service(transport), default_catalogue().declaration)
    assert set(snapshot.hosts) == assets
    assert all("cpb-stor.evogrid.internal" not in host.dns_names for host in snapshot.hosts.values())
    assert snapshot.dns_resolutions["cpb-stor.evogrid.internal"].status in {"ambiguous", "conflict", "unmatched"}


async def test_expired_dns_only_names_stop_resolving_but_registered_aliases_survive(monkeypatch):
    snapshot = graph()
    await enrich(snapshot, service(), default_catalogue().declaration)
    repository = Topology2Repository(type("Reader", (), {"catalogue": default_catalogue()})())
    repository._resident = ResidentGraph(snapshot, "dns-generation", iso_time())
    assert repository.resolve_reference("CPB-STOR.EVOGRID.INTERNAL.") == [asset(4)]
    expires = datetime.fromisoformat(snapshot.hosts[asset(4)].dns_names["cpb-stor.evogrid.internal"].expires_at).timestamp()
    monkeypatch.setattr("nerdush.topology2.dns_enrichment.time.time", lambda: expires + 1)
    assert not repository.resolve_reference("cpb-stor.evogrid.internal")
    assert repository.resolve_reference("pve1.evogrid.internal") == [asset(2)]
    assert "cpb-stor.evogrid.internal" not in snapshot.identity_references


async def test_expired_dns_names_are_not_bound_by_cypher_identity_selection(settings, monkeypatch):
    snapshot = graph()
    await enrich(snapshot, service(), default_catalogue().declaration)
    query = engine(settings, snapshot)
    statement = "MATCH (h:Host {name:'cpb-stor.evogrid.internal'}) RETURN h.name AS host"
    preview = await query.query(statement, scope="provenance")
    assert query.result(preview["result_ref"], scope="provenance")["rows"] == [{"host": "node3"}]
    expires = datetime.fromisoformat(snapshot.hosts[asset(4)].dns_names["cpb-stor.evogrid.internal"].expires_at).timestamp()
    monkeypatch.setattr("nerdush.topology2.dns_enrichment.time.time", lambda: expires + 1)
    preview = await query.query(statement, scope="provenance")
    assert query.result(preview["result_ref"], scope="provenance")["rows"] == []


async def test_mount_short_names_use_reporter_search_domains_without_changing_source():
    snapshot = graph()
    client = snapshot.hosts[asset(2)]
    client.storage.mounts["/cpb"] = replace(client.storage.mounts["/cpb"], source="cpb-stor:/export")
    client.network = replace(client.network, dns_search=["evogrid.internal"])
    await enrich(snapshot, service(), default_catalogue().declaration)
    assert client.storage.mounts["/cpb"].source_host == "node3"
    assert client.storage.mounts["/cpb"].source == "cpb-stor:/export"


async def test_failed_questions_are_visible_in_retained_result_and_cancellation_releases_slots():
    async def timeout(*args):
        raise TimeoutError
    resolver = service(timeout)
    result = retained_report(await resolver.resolve(["missing.example"], mode="forward"))
    assert result["execution_status"] == "failed" and result["issues"]
    assert all(value["availability"] == "source_failed" for value in result["observations"]["groups"].values())
    started = asyncio.Event()
    async def block(*args):
        started.set()
        await asyncio.Future()
    resolver = service(block, concurrency=1)
    work = asyncio.create_task(resolver.resolve(["a.example"]))
    await started.wait()
    work.cancel()
    with pytest.raises(asyncio.CancelledError):
        await work
    assert resolver._semaphore._value == 1


def test_fstab_discovers_only_remote_authority_without_credentials_or_local_sources():
    rows = fstab_references("""# stor.example:/comment /comment nfs defaults 0 0
UUID=local / ext4 defaults 0 0
store.example:/export /mount nfs defaults 0 0
//user.name:secret.example@files.example/share /files cifs password=other.example 0 0
[2001:db8::10]:/export /ipv6 nfs4 defaults 0 0
""")
    assert {row["name"] for row in rows} == {"store.example", "files.example", "2001:db8::10"}
    assert "secret" not in json.dumps(rows) and "password" not in json.dumps(rows)


def test_reference_policy_keeps_endpoints_and_excludes_unrelated_descriptions():
    snapshot = graph()
    from nerdush.topology2.records import Os, from_mapping
    snapshot.hosts[asset(2)].os = from_mapping(Os, {"description": "probe.example " + "x" * 2000})
    refs, issues = discover(snapshot, policy(max_reference_chars_per_host=1024))
    assert "probe.example" not in refs
    assert "cpb-stor.evogrid.internal" in refs
    assert any(row["path"].startswith("storage.mounts.") for row in refs["cpb-stor.evogrid.internal"])
    refs, issues = discover(snapshot, policy(max_reference_chars_per_host=1024, reference_paths=["os"]))
    assert "probe.example" in refs and issues  # Explicit operator overrides retain bounds.


async def test_model_dns_tool_retains_full_results_and_uses_declared_schema(settings):
    query = engine(settings, graph()).graph
    tool = register_dns_tool(service(), query, standard=settings.agent.interface_standard,
        declaration=settings.agent.e0_declaration, tool_logging=ToolLoggingSettings(enabled=False))
    assert set(tool.args) == {"targets", "mode", "record_types", "force_refresh"}
    response = await tool.ainvoke({"targets": ["node3.evogrid.internal"], "mode": "cross", "record_types": [], "force_refresh": False})
    result = json.loads(response)
    assert result["result_ref"]
    retained = query.result(result["result_ref"], scope=graph_scope())
    assert any(row["record_type"] == "PTR" and row["forward_confirmed"] for row in retained["rows"])
    assert snapshot_unchanged(query.repository.snapshot)


def snapshot_unchanged(snapshot):
    return not snapshot.dns_lookups and all(not host.dns_names for host in snapshot.hosts.values())
