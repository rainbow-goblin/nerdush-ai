"""Exercise pfSense transport, parsing, graph ownership and public Cypher offline."""
from pathlib import Path

import pytest

from nerdush.config import TopologyCollectorSettings, load_settings
from nerdush.discovery import pfsense_config as transport
from nerdush.discovery.linux_openssh import LinuxTarget
from nerdush.topology2 import connection_inventory as connections
from nerdush.topology2 import enrichment as enrichment_module
from nerdush.topology2.build import build
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.dump import as_tree
from nerdush.topology2.enrichment_collectors import load_standard
from nerdush.topology2.enrichment_projection import project
from nerdush.topology2.merge import reindex
from nerdush.topology2.pfsense_projection import project_config
from nerdush.topology2.records import Snapshot, from_mapping, to_mapping
from nerdush.topology2.sources import RawData

CAPTURED = '2026-10-17T00:00:00Z'
XML = '''<pfsense>
<system><hostname>HOST</hostname><domain>evogrid.internal</domain><dnsserver>192.168.75.235</dnsserver>
<timeservers>ntp1.example ntp2.example</timeservers><user><password>NEVER-RETAIN</password></user></system>
<interfaces><lan><if>ix0</if><ipaddr>192.168.55.251</ipaddr><subnet>22</subnet><enable/></lan>
<opt1><if>ix1</if><ipaddr>192.168.75.251</ipaddr><subnet>22</subnet>
<ipaddrv6>2001:db8::1</ipaddrv6><subnetv6>64</subnetv6><enable/></opt1></interfaces>
<gateways><gateway_item><name>GW</name><interface>lan</interface><gateway>192.168.55.1</gateway></gateway_item></gateways>
<staticroutes><route><network>10.1.0.0/16</network><gateway>GW</gateway><disabled/></route>
<route><network>10.2.0.0/16</network><gateway>MISSING</gateway></route></staticroutes>
<virtualip><vip><mode>carp</mode><interface>lan</interface><subnet>192.168.55.230</subnet><subnet_bits>22</subnet_bits>
<vhid>3</vhid><advbase>1</advbase><advskew>0</advskew><password>NEVER-RETAIN</password></vip></virtualip>
<hasync><pfsyncenabled/><pfsyncpeerip>10.30.40.2</pfsyncpeerip><pfsyncinterface>opt1</pfsyncinterface>
<synchronizetoip>10.30.40.2</synchronizetoip><synchronizedns/><synchronizeusers>0</synchronizeusers></hasync>
<unbound><enable>yes</enable><active_interface>lan,opt1</active_interface><hosts><host>pf1</host><domain>evogrid.internal</domain>
<ip>192.168.55.250 2001:db8::250</ip><aliases><item><host>dns</host><domain>other.internal</domain></item></aliases></hosts>
<domainoverrides><domain>corp.internal</domain><ip>192.168.55.250@5353</ip></domainoverrides></unbound>
<ntpd><interface>lan,opt1</interface><prefer>ntp1.example</prefer><ispool>ntp2.example</ispool></ntpd>
<installedpackages><haproxy><enable>0</enable><ha_backends><item><name>api</name><backend_serverpool>pool</backend_serverpool>
<a_extaddr><item><extaddr>192.168.55.230</extaddr><extaddr_port>443</extaddr_port></item></a_extaddr></item></ha_backends>
<ha_pools><item><name>pool</name><ha_servers><item><name>node1</name><address>192.168.55.161</address><port>6443</port></item></ha_servers></item></ha_pools>
<dns_resolvers><item><name>dns</name><server>192.168.55.250</server><port>bad</port></item></dns_resolvers></haproxy></installedpackages>
<filter><rule><type>block</type><interface>lan</interface><ipprotocol>inet</ipprotocol><source><network>lan</network><not/></source>
<destination><address>servers</address><port>443</port></destination></rule></filter>
<nat><outbound><mode>advanced</mode><rule><interface>lan</interface><source><address>servers</address></source><target>192.168.55.230</target></rule></outbound></nat>
<aliases><alias><name>servers</name><type>host</type><address>192.168.55.161 192.168.55.162</address></alias></aliases>
</pfsense>'''


@pytest.fixture
def settings(monkeypatch, tmp_path):
    """Load operator policy with isolated connection inventory paths and no probes."""
    monkeypatch.setenv('NERDUSH_TELEGRAM_BOT_TOKEN', 'offline-pfsense-test')
    result = load_settings(Path(__file__).parents[1] / 'config.yml')
    result.topology.collectors = TopologyCollectorSettings(check_mk=True, pfsense_config=True)
    result.topology.inventory_platforms = {'pf01': 'pfsense', 'pf02': 'pfsense', 'pf1.evogrid.internal': 'pfsense'}
    baseline = tmp_path / 'hosts'
    baseline.write_text('[managed]\n')
    result.topology.ansible_inventory_baseline = str(baseline)
    result.topology.runtime_inventory_path = str(tmp_path / 'ansible-hosts')
    result.topology.inventory_lock_path = str(tmp_path / '.ansible-hosts.lock')
    result.topology.service_probes_enabled = False
    return result


def source_payload(host='pf01'):
    """Use the actual XML parser and graph projection, without transport I/O."""
    return project_config(transport.parse_pfsense_config(XML.replace('HOST', host), source_host=host))


def test_configuration_semantics_preserve_alias_domains_flags_and_references():
    """False flags, aliases, route references and virtual ownership stay distinguishable."""
    payload = source_payload()
    network = payload['projected_network']
    services = payload['projected_services']
    dns = services['pfsense_config:dns']['dns']
    assert {(r['name'], r['record_type']) for r in dns['records']} == {
        ('pf1.evogrid.internal', 'A'), ('pf1.evogrid.internal', 'AAAA'),
        ('dns.other.internal', 'A'), ('dns.other.internal', 'AAAA')}
    assert dns['listen_interfaces'] == ['ix0', 'ix1']
    assert dns['domain_overrides'][0]['server'] == '192.168.55.250@5353'
    assert network['configured_routes'][0]['gateway'] == '192.168.55.1'
    assert network['configured_routes'][0]['interface'] == 'ix0'
    assert network['configured_routes'][0]['disabled'] is True
    assert 'gateway' not in network['configured_routes'][1]
    assert network['configured_routes'][1]['gateway_name'] == 'MISSING'
    assert network['virtual_ips'][0]['shared'] is True
    assert network['virtual_ips'][0]['vhid'] == 3
    assert 'state' not in network['virtual_ips'][0]
    assert network['high_availability']['synchronized_sections'] == ['dns']
    ntp = services['pfsense_config:ntp']['ntp']
    assert 'enabled' not in ntp and ntp['preferred_servers'] == ['ntp1.example']
    assert ntp['pool_servers'] == ['ntp2.example']
    assert services['pfsense_config:haproxy']['proxy']['enabled'] is False
    rule = services['pfsense_config:firewall']['firewall']['rules'][0]
    assert rule['source_negated'] and rule['ip_version'] == 'inet' and 'protocol' not in rule
    assert services['pfsense_config:firewall']['firewall']['outbound_nat'][0]['source'] == 'servers'
    assert 'NEVER-RETAIN' not in str(payload)


def test_invalid_vip_preserves_valid_siblings_and_precise_branch_coverage():
    """One malformed VIP must not erase other VIPs or independent service configuration."""
    payload = transport.parse_pfsense_config(XML.replace('HOST', 'pf01'))
    payload['virtual_ips'].append({'address': 'bad', 'prefix': '999', 'mode': 'carp', 'interface': 'lan'})
    payload = project_config(payload)
    standard = load_standard(str(Path(__file__).parents[1] / 'YAML/enrichment.yml'), default_catalogue().declaration)
    observations = {v.path: v for v in project('pfsense_config', payload, standard,
        default_catalogue().declaration, platform='pfsense', observed_at=CAPTURED)}
    assert not observations['network'].complete
    assert observations['services'].complete
    assert observations['network'].value['virtual_ips'][0]['address'] == '192.168.55.230'
    assert observations['network'].value['virtual_ips'][1]['reported_address'] == 'bad'
    assert observations['services'].value['pfsense_config:dns']['dns']['records']


def raw():
    """Only two devices have hardware registration; the third is an explicit inventory target."""
    names = {'pf01': '192.168.55.251', 'pf02': '192.168.55.235'}
    inventories = {name: {'Nodes': {'hardware': {'Nodes': {'system': {'Attributes': {'Pairs': {
        'uuid': f'11111111-2222-3333-4444-55555555555{i}', 'manufacturer': 'Netgate',
        'model': 'Firewall', 'serial': f'PF-SERIAL-{i}'}}}}}}} for i, name in enumerate(names)}
    return RawData(hosts={name: {'name': name, 'address': address} for name, address in names.items()}, inventory=inventories)


async def acquired(settings, monkeypatch, tmp_path, previous=None, fail=False):
    """Run the existing acquisition dispatcher with just SCP and Ansible execution replaced."""
    monkeypatch.setattr(enrichment_module, 'resolve_inventory', lambda *_: {})
    captured = []
    def stage(content, *_):
        path = tmp_path / 'staged-hosts'
        path.write_text(content)
        return str(path)
    monkeypatch.setattr(connections, 'stage_validated', stage)
    from nerdush.topology2 import collector_adapters
    monkeypatch.setattr(collector_adapters, 'ssh_target', lambda target, *_: LinuxTarget(target.name, target.address, user='root'))
    def read(target, **kwargs):
        captured.append(target.name)
        assert kwargs['remote_path'] == '/cf/conf/config.xml'
        if fail:
            raise RuntimeError('offline simulated SCP failure')
        return XML.replace('HOST', target.name.split('.')[0]).encode()
    monkeypatch.setattr(transport, '_read_config_via_scp', read)
    enricher = enrichment_module.GraphEnricher(settings.topology, default_catalogue().declaration)
    result = await enricher.acquire(raw(), previous)
    return build(raw(), enrichment=result), result, captured


async def test_three_configured_devices_are_collected_without_merging_pf1_pf01(settings, monkeypatch, tmp_path):
    """The config selects three collectors, and safe config survives missing hardware identity."""
    snapshot, _, captured = await acquired(settings, monkeypatch, tmp_path)
    assert set(captured) == {'pf01', 'pf02', 'pf1.evogrid.internal'}
    assert {h.name for h in snapshot.hosts.values()} == {'pf01', 'pf02'}
    pending = snapshot.monitoring_targets['pf1.evogrid.internal']
    assert pending.services['pfsense_config:dns'].dns.records
    assert pending.sources['pfsense_config'].patch.services
    assert pending.sources['pfsense_config'].raw.objects
    assert 'NEVER-RETAIN' not in str(to_mapping(snapshot))
    for host in snapshot.hosts.values():
        assert host.sources['pfsense_config'].patch.network.virtual_ips
        assert host.services['pfsense_config:haproxy'].proxy.frontends[0].default_pool == 'pool'
        assert 'pf1.evogrid.internal' not in host.aliases
        assert host.dns_names == {}
    assert len(snapshot.by_ip['192.168.55.230']) == 2
    restored = from_mapping(Snapshot, as_tree(snapshot)['root'])
    reindex(restored)
    assert len(restored.by_ip['192.168.55.230']) == 2
    assert restored.monitoring_targets['pf1.evogrid.internal'].sources['pfsense_config'].raw


async def test_failed_refresh_retains_original_config_for_registered_and_unresolved(settings, monkeypatch, tmp_path):
    """A transport failure preserves configuration and timestamps for both graph populations."""
    first, _, _ = await acquired(settings, monkeypatch, tmp_path)
    second, _, _ = await acquired(settings, monkeypatch, tmp_path, previous=first, fail=True)
    for name in ('pf01', 'pf02'):
        host = next(h for h in second.hosts.values() if h.name == name)
        assert host.services['pfsense_config:dns'].dns.records
    old = first.monitoring_targets['pf1.evogrid.internal'].sources['pfsense_config']
    new = second.monitoring_targets['pf1.evogrid.internal'].sources['pfsense_config']
    assert new.patch.services and new.raw.observed_at == old.raw.observed_at
    assert new.metadata.state == 'failed'


async def test_public_cypher_can_read_service_configuration_and_unresolved_target(settings, monkeypatch, tmp_path):
    """The same executable catalogue exposes owner-scoped DNS, HAProxy, VIP and HA records."""
    from nerdush.infrastructure_query.engine import InfrastructureQueryService
    from nerdush.topology2.livestatus import build_reader
    from nerdush.topology2.query import GraphQueryService
    from nerdush.topology2.repository import ResidentGraph, Topology2Repository
    snapshot, _, _ = await acquired(settings, monkeypatch, tmp_path)
    repository = Topology2Repository(build_reader('/unused', default_catalogue()), live_enabled=False)
    repository._resident = ResidentGraph(snapshot, 'pf-test', CAPTURED)
    graph = GraphQueryService(repository, settings.agent.topology2_query, observations=settings.agent.observations)
    graph.begin_scope('pf-test')
    service = InfrastructureQueryService(graph, None, repository, priority=('cache',), enabled=lambda k: k == 'cache',
        standard=settings.agent.interface_standard, settings=settings.agent.infrastructure_query, declaration=settings.agent.e0_declaration)
    response = await service.query("MATCH (h:Host)-[:HAS_SERVICE]->(s:Service) WHERE s.kind='dns' UNWIND s.dns.records AS r RETURN h.name AS provider,r.name AS name,r.value AS address ORDER BY provider,name,address", scope='pf-test')
    assert len(service.result(response['result_ref'], scope='pf-test')['rows']) == 8
    response = await service.query("MATCH (t:MonitoringTarget) WHERE t.name=$host UNWIND t.services AS s UNWIND s.dns.records AS r RETURN t.name AS provider,r.name AS name,r.value AS address", parameters={'host': 'pf1.evogrid.internal'}, scope='pf-test')
    assert len(service.result(response['result_ref'], scope='pf-test')['rows']) == 4
