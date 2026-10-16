"""Guard real Linux/FreeBSD setup shapes and source reconciliation boundaries."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
from nerdush.config import GraphEnrichmentSettings, TopologySettings
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.enrichment import EnrichmentPass
from nerdush.topology2.enrichment_collectors import load_standard
from nerdush.topology2.enrichment_projection import _addresses, project
from nerdush.topology2.extensions import capture
from nerdush.topology2.normalization import normalize
from nerdush.topology2.reconciliation import equivalent
from nerdush.topology2.build import build
from nerdush.topology2.sources import RawData

SCHEMA = default_catalogue().declaration
STANDARD = load_standard(str(Path(__file__).parents[1] / 'YAML/enrichment.yml'), SCHEMA)
UUID = '84cbee16-2df4-4379-9aa7-a949b150c4e7'
OTHER_ORDER = '16eecb84-f42d-7943-9aa7-a949b150c4e7'


@pytest.mark.parametrize('row,expected', [
    ({'ipv4': {'address': '192.0.2.1', 'prefix': '24', 'netmask': '255.255.255.0'}}, {'192.0.2.1': 24}),
    ({'ipv4': [{'address': '192.0.2.2', 'netmask': '255.255.255.0'}], 'ipv6': [{'address': 'fe80::1%lo0', 'prefix': '64'}]}, {'192.0.2.2': 24, 'fe80::1%lo0': 64}),
])
def test_setup_ip_shapes_keep_actual_prefixes(row, expected):
    """Accept Linux text prefixes and FreeBSD lists without inventing a prefix."""
    result, issues = _addresses(row)
    assert not issues
    assert {ip: value['prefix'] for ip, value in result.items()} == expected


@pytest.mark.parametrize('prefix', [True, '-1', '129', 'bad', None])
def test_invalid_prefix_does_not_become_an_address(prefix):
    result, issues = _addresses({'ipv6': [{'address': '2001:db8::1', 'prefix': prefix}]})
    assert not result and issues


def test_freebsd_count_is_logical_and_linux_keeps_socket_topology():
    bsd = normalize({'ansible_processor_count': '80', 'ansible_architecture': 'amd64'}, 'Cpu', source='ansible.cpu', platform='freebsd')
    assert bsd.value == {'architecture': 'amd64', 'vcpus': 80} and not bsd.issues
    linux = normalize({'ansible_processor_count': 2, 'ansible_processor_cores': 6, 'ansible_processor_threads_per_core': 2, 'ansible_processor_vcpus': 24}, 'Cpu', source='ansible.cpu', platform='linux')
    assert linux.value == {'sockets': 2, 'cores_per_socket': 6, 'threads_per_core': 2, 'vcpus': 24}


def test_unavailable_values_are_excluded_but_damage_is_reported():
    row = normalize({'name': 'lo0', 'macaddress': 'unknown', 'speed': -1}, 'Interface', source='ansible.interface', platform='freebsd')
    assert 'mac' not in row.value and 'speed_mbps' not in row.value
    assert not set(row.issues) - set(row.excluded)
    damaged = normalize({'name': 'eno1', 'macaddress': 'broken', 'speed': -2}, 'Interface', source='ansible.interface', platform='linux')
    assert len(damaged.issues) == 2


def test_source_address_gap_does_not_poison_physical_port_coverage():
    payload = {'ansible_interfaces': ['eno1'], 'ansible_eno1': {'pciid': '0000:01:00.0', 'macaddress': '02:00:00:00:00:01', 'ipv4': {'address': '192.0.2.1'}}}
    observations = {o.path: o for o in project('ansible_facts', payload, STANDARD, SCHEMA, platform='linux', observed_at='2026-10-09T00:00:00Z')}
    assert observations['network'].state == 'partial'
    assert observations['hardware.ports'].state == 'ok'


@pytest.mark.parametrize('ambiguous', [False, True])
def test_address_only_duplicates_require_one_exact_owner_and_preserve_raw(ambiguous):
    """Repeated address evidence is not another NIC; shared ownership stays unknown."""
    secondary = {'address': '192.0.2.20', 'prefix': '24'}
    full = {'device': 'eth0', 'pciid': '0000:01:00.0', 'module': 'virtio_net',
            'ipv4_secondaries': [secondary], 'mtu': 1500}
    payload = {'ansible_interfaces': ['eth0', 'arbitrary_label'], 'ansible_eth0': full,
               'ansible_arbitrary_label': {'ipv4_secondaries': [secondary]}}
    if ambiguous:
        payload['ansible_interfaces'].append('eth1')
        payload['ansible_eth1'] = {**full, 'device': 'eth1', 'pciid': '0000:02:00.0'}
    before = deepcopy(payload)
    observations = {o.path: o for o in project('ansible_facts', payload, STANDARD, SCHEMA,
                    platform='linux', observed_at='2026-10-09T00:00:00Z')}
    interfaces = observations['network'].value['interfaces']
    assert ('arbitrary_label' in interfaces) is ambiguous
    assert interfaces['eth0']['addresses'] == {'192.0.2.20': {'prefix': 24, 'dns_names': []}}
    assert len(observations['hardware.ports'].value) == (2 if ambiguous else 1)
    raw = capture('ansible_facts', payload, SCHEMA, '2026-10-09T00:00:00Z', standard=STANDARD)
    assert 'ansible_arbitrary_label' in raw['objects']
    assert payload == before


@pytest.mark.parametrize('extra', [{'device': 'different'}, {'mtu': 1500}, {'ipv4_secondaries': [{'address': '192.0.2.20', 'prefix': '25'}]}])
def test_distinct_or_conflicting_address_records_are_not_suppressed(extra):
    address = {'address': '192.0.2.20', 'prefix': '24'}
    payload = {'ansible_interfaces': ['eth0', 'eth0_0'],
               'ansible_eth0': {'device': 'eth0', 'ipv4_secondaries': [address]},
               'ansible_eth0_0': {'ipv4_secondaries': [address], **extra}}
    observations = {o.path: o for o in project('ansible_facts', payload, STANDARD, SCHEMA,
                    platform='linux', observed_at='2026-10-09T00:00:00Z')}
    assert len(observations['network'].value['interfaces']) == 2


@pytest.mark.parametrize('left,right,path,same', [
    (UUID, OTHER_ORDER, 'hardware.server.product_uuid', True),
    (UUID, '84cbee16-2df4-4379-9aa7-a949b150c4e8', 'hardware.server.product_uuid', False),
    ('Bookworm', 'bookworm', 'codename', True),
    ('12', '12.14', 'os.version', True),
    ('12.1', '12.2', 'os.version', False),
    ('12', '12.14', 'bios.version', False),
    ('Debian GNU/Linux 12 (bookworm)', 'Debian', 'product', True),
    ('Ubuntu', 'Debian', 'product', False),
])
def test_declared_equivalence_is_narrow(left, right, path, same):
    assert equivalent(left, right, path, SCHEMA.normalization['reconciliation']) is same


def test_uuid_encoding_is_reconciled_without_erasing_source_value():
    enrichment = EnrichmentPass(STANDARD, SimpleNamespace(source_priority=['check_mk', 'ansible_facts']))
    enrichment.add('srv', 'ansible_facts', {'ansible_system': 'Linux', 'ansible_product_uuid': OTHER_ORDER, 'ansible_memtotal_mb': 1024}, SCHEMA, '2026-10-09T00:00:00Z')
    raw = RawData(hosts={'srv': {'name': 'srv', 'labels': {'cmk/os_family': 'linux'}}}, inventory={'srv': {'Nodes': {'hardware': {'Nodes': {'system': {'Attributes': {'Pairs': {'uuid': UUID}}}}}}}})
    host = next(iter(build(raw, enrichment=enrichment).hosts.values()))
    assert host.hardware.server.product_uuid == UUID
    assert host.hardware.memory.usable_bytes == 1073741824
    assert host.sources['ansible_facts'].patch.hardware.server.product_uuid == OTHER_ORDER
    assert host.sources['ansible_facts'].metadata.state == 'ok'


def test_declared_raw_selection_does_not_report_intentional_omissions():
    result = capture('ansible_facts', {'ansible_product_uuid': UUID, 'ansible_env': {'PASSWORD': 'secret'}, 'ansible_date_time': {}, 'ansible_user_id': 'root'}, SCHEMA, '2026-10-09T00:00:00Z', standard=STANDARD)
    assert result['complete'] and not result['issues']
    assert set(result['objects']) == {'ansible_product_uuid'}


def test_calendar_dates_use_explicit_timezone_and_declared_text_formats():
    declaration = deepcopy(SCHEMA)
    declaration.normalization['profiles']['checkmk.bios']['fields']['date']['steps'][0]['timezone'] = 'Asia/Jerusalem'
    result = normalize({'date': 1652216400.0}, 'Bios', declaration, source='checkmk.bios')
    assert result.value['date'] == '2022-05-11'
    text = normalize({'ansible_bios_date': '05/11/2022'}, 'Bios', source='ansible.bios')
    assert text.value['date'] == result.value['date']
    assert normalize({'ansible_bios_date': '05/12/2022'}, 'Bios', source='ansible.bios').value['date'] != result.value['date']
    assert normalize({'ansible_bios_date': '05/04/12  '}, 'Bios', source='ansible.bios').value['date'] == '2012-05-04'


def test_repository_binds_calendar_timezone_without_mutating_shared_catalogue():
    """Exercise production configuration binding before any transport is called."""
    from nerdush.topology2.repository import build_repository
    policy = GraphEnrichmentSettings(standard_file=str(Path(__file__).parents[1] / 'YAML/enrichment.yml'), source_priority=['check_mk'], include_inventory_hosts=True, concurrency=1, host_timeout_seconds=10, inventory_timeout_seconds=5, checkmk_inventory_timezone='Asia/Jerusalem')
    settings = TopologySettings(collectors={'check_mk': True}, enrichment=policy)
    transport = SimpleNamespace(livestatus_socket='/unused', query_timeout_seconds=1, max_concurrent_queries=1)
    repo = build_repository(transport, topology_settings=settings)
    declaration = repo.reader.catalogue.declaration
    assert normalize({'date': 1652216400.0}, 'Bios', declaration, source='checkmk.bios').value['date'] == '2022-05-11'
    assert 'timezone' not in default_catalogue().declaration.normalization['profiles']['checkmk.bios']['fields']['date']['steps'][0]


def test_missing_interface_record_prevents_authoritative_empty_port_clear():
    observations = {o.path: o for o in project('ansible_facts', {'ansible_interfaces': ['eno1']}, STANDARD, SCHEMA, platform='linux', observed_at='2026-10-09T00:00:00Z')}
    assert observations['hardware.ports'].state == 'partial'


def test_product_role_replaces_retained_packaging_role():
    """A real server model must override Desktop packaging on a refresh."""
    first = EnrichmentPass(STANDARD, SimpleNamespace(source_priority=['check_mk', 'ansible_facts']))
    data = RawData(hosts={'srv': {'name': 'srv', 'labels': {'cmk/os_family': 'linux'}}}, inventory={'srv': {'Nodes': {'hardware': {'Nodes': {'system': {'Attributes': {'Pairs': {'uuid': UUID, 'manufacturer': 'Supermicro'}}}, 'chassis': {'Attributes': {'Pairs': {'type': 'Desktop'}}}}}}}})
    old = build(data, enrichment=first)
    assert next(iter(old.hosts.values())).device_type == 'workstation'
    second = EnrichmentPass(STANDARD, SimpleNamespace(source_priority=['check_mk', 'ansible_facts']), previous=old)
    second.add('srv', 'ansible_facts', {'ansible_system': 'Linux', 'ansible_system_vendor': 'Supermicro', 'ansible_product_name': 'H8DA8/H8DAR', 'ansible_product_uuid': UUID, 'ansible_form_factor': 'Desktop'}, SCHEMA, '2026-10-09T00:00:00Z')
    host = next(iter(build(data, enrichment=second).hosts.values()))
    assert host.machine_type == 'physical' and host.device_type == 'server'
    assert host.hardware.server.form_factor == 'Desktop'


def test_actual_uuid_conflict_retains_safe_audit_without_canonical_contribution():
    """A different machine remains quarantined, with both identities reviewable."""
    enrichment = EnrichmentPass(STANDARD, SimpleNamespace(source_priority=['check_mk', 'ansible_facts']))
    different = '84cbee16-2df4-4379-9aa7-a949b150c4e8'
    enrichment.add('srv', 'ansible_facts', {'ansible_system': 'Linux', 'ansible_product_uuid': different, 'ansible_memtotal_mb': 1024}, SCHEMA, '2026-10-09T00:00:00Z')
    raw = RawData(hosts={'srv': {'name': 'srv', 'labels': {'cmk/os_family': 'linux'}}}, inventory={'srv': {'Nodes': {'hardware': {'Nodes': {'system': {'Attributes': {'Pairs': {'uuid': UUID}}}}}}}})
    snapshot = build(raw, enrichment=enrichment)
    host = next(iter(snapshot.hosts.values()))
    evidence = host.sources['ansible_facts']
    assert evidence.metadata.state == 'failed' and evidence.metadata.observed_at
    assert evidence.raw.objects['ansible_product_uuid'].fields['/'].text == different
    assert not evidence.coverage and evidence.patch.hardware is None
    assert host.hardware.memory is None or host.hardware.memory.usable_bytes is None
    assert snapshot.inventory_report['conflicts'][0]['reason'] == 'hardware identity conflict'


@pytest.mark.parametrize('left,right,path', [('Ubuntu 20.04 LTS', 'Ubuntu 22.04 LTS', 'os.product'), ('1', '1.2', 'hardware.server.version')])
def test_detailed_product_versions_and_hardware_revisions_still_conflict(left, right, path):
    """Representation equivalence must not hide an actual revision change."""
    assert not equivalent(left, right, path, SCHEMA.normalization['reconciliation'])
