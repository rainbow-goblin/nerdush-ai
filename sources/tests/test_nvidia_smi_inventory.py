"""NVIDIA XML -> existing Ansible facts -> canonical/semantic GPU -> Cypher."""
from copy import deepcopy

import pytest
from test_ansible_gpu_inventory import PCI, collect, snapshot
from test_graph_enrichment import settings as settings  # noqa: PLC0414
from test_graph_enrichment import standard as standard  # noqa: PLC0414

from nerdush.config import Topology2QuerySettings
from nerdush.discovery.nvidia_smi import merge_nvidia, nvidia_inventory
from nerdush.discovery.pci import gpu_inventory
from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.cypher_graph import GraphSchema, GraphView
from nerdush.topology2.cypher_parser import parse
from nerdush.topology2.cypher_runtime import Executor, Validator
from nerdush.topology2.query_common import WorkBudget

# Representative XML structure for the values in the operator's console example.
XML = '''<?xml version="1.0"?>
<!DOCTYPE nvidia_smi_log SYSTEM "nvsmi_device_v12.dtd">
<nvidia_smi_log><driver_version>535.54.03</driver_version><cuda_version>12.2</cuda_version>
<attached_gpus>1</attached_gpus><gpu id="00000000:02:00.0">
<product_name>NVIDIA RTX A5000</product_name><uuid>GPU-one</uuid><serial>N/A</serial>
<pci><pci_bus_id>00000000:02:00.0</pci_bus_id></pci>
<fb_memory_usage><total>24564 MiB</total><used>1 MiB</used><free>24563 MiB</free></fb_memory_usage>
<bar1_memory_usage><total>256 MiB</total></bar1_memory_usage>
<processes><process_info><process_name>not-in-inventory</process_name></process_info></processes>
</gpu></nvidia_smi_log>'''


def test_versions_name_and_vram_come_from_their_own_xml_fields():
    parsed = nvidia_inventory(XML)
    assert not parsed.issues
    assert parsed.rows == [{'pci_address': '00000000:02:00.0', 'vendor': 'NVIDIA Corporation',
        'vendor_id': '10de', 'inventory_reported': True, 'model': 'NVIDIA RTX A5000',
        'uuid': 'GPU-one', 'driver_version': '535.54.03', 'cuda_version': '12.2',
        'memory_bytes': 24564 * 1024**2}]
    assert 'not-in-inventory' not in str(parsed)


def test_multiple_gpus_join_by_domain_and_bus_not_order_or_matching_model():
    second = XML.split('<gpu ',1)[1].split('</gpu>')[0]
    second = '<gpu '+second.replace('00000000:02:00.0','00000001:03:00.0').replace('24564 MiB','40960 MiB').replace('GPU-one','GPU-two')+'</gpu>'
    parsed = nvidia_inventory(XML.replace('<attached_gpus>1','<attached_gpus>2').replace('<gpu ',second+'<gpu ',1))
    assert not parsed.issues
    pci = gpu_inventory(PCI).rows
    before = deepcopy(pci)
    merged = merge_nvidia(pci, parsed.rows)
    assert pci == before and len(merged) == 3
    by_key = {r['pci_address']:r for r in merged}
    assert by_key['00000000:02:00.0']['memory_bytes'] == 24564 * 1024**2
    assert by_key['00000001:03:00.0']['memory_bytes'] == 40960 * 1024**2
    assert 'memory_bytes' not in by_key['00000000:00:02.0']
    assert by_key['00000000:02:00.0']['raw_record'].startswith('Slot:')


def test_unknown_memory_is_not_replaced_by_bar1_or_usage_and_versions_are_optional():
    row = nvidia_inventory(XML.replace('24564 MiB','N/A').replace('12.2','N/A')).rows[0]
    assert 'memory_bytes' not in row and 'cuda_version' not in row
    assert row['driver_version'] == '535.54.03'


@pytest.mark.parametrize('value',['garbage','<wrong/>', XML.replace('00000000:02:00.0','bad'),
    XML.replace('<attached_gpus>1','<attached_gpus>2')])
def test_invalid_or_inconsistent_xml_is_explicitly_partial(value):
    assert nvidia_inventory(value).issues


def test_optional_command_preserves_pci_inventory_when_not_installed(monkeypatch,standard,settings,caplog):
    payload,_,complete=collect(monkeypatch,standard,settings,nvidia_result={'rc':127,'stdout':''})
    assert complete and len(payload['ansible_gpus'])==3
    assert payload['_branch_complete']['hardware.gpus']
    assert 'WARNING' not in caplog.text


def test_nvidia_data_passes_the_real_projection_semantic_references_and_query(monkeypatch,standard,settings):
    payload,_,complete=collect(monkeypatch,standard,settings,nvidia_result={'rc':0,'stdout':XML},reverse=True)
    assert complete and len(payload['ansible_gpus'])==3
    graph=snapshot(standard,settings,payload)
    host=next(iter(graph.hosts.values()))
    gpu=host.hardware.gpus['00000000:02:00.0']
    assert gpu.model=='NVIDIA RTX A5000' and gpu.memory_bytes==24564*1024**2
    assert (gpu.driver_version,gpu.cuda_version)==('535.54.03','12.2')
    semantic=graph.semantic.gpus['srv|00000000:02:00.0']
    assert semantic.memory_bytes==gpu.memory_bytes and semantic.driver_version==gpu.driver_version
    limits=Topology2QuerySettings()
    schema=GraphSchema(default_catalogue().declaration)
    query=parse("MATCH (g:SemanticGpu) WHERE g.model='NVIDIA RTX A5000' "
        "RETURN g.host AS host,g.model AS model,g.memory_bytes AS vram,g.driver_version AS driver,g.cuda_version AS cuda",limits)
    Validator(schema,{},{}).validate(query)
    runner=Executor(GraphView(graph,schema,WorkBudget(limits)),{})
    result=runner.result(runner.run(query))
    assert result['rows']==[{'host':'srv','model':'NVIDIA RTX A5000','vram':24564*1024**2,'driver':'535.54.03','cuda':'12.2'}]
    from nerdush.topology2.field_references import ReferenceFields
    assert isinstance(semantic,ReferenceFields) and semantic._storage_mask
