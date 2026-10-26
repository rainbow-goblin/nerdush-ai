"""Keep export ACLs separate from observed mounts and monitoring descriptors."""
from test_ansible_gpu_inventory import collect, snapshot
from test_graph_enrichment import settings as settings  # noqa: PLC0414
from test_graph_enrichment import standard as standard  # noqa: PLC0414

from nerdush.discovery.nfs_exports import export_inventory

EXPORTS=r'''/data
 192.0.2.0/24(sync,rw,root_squash)
/data 198.51.100.0/24(sync,ro)
/other\040path <world>(sync,ro)
'''


def test_export_selectors_and_options_remain_attached_to_their_own_path():
    rows,issues=export_inventory(EXPORTS)
    assert not issues and len(rows)==2
    assert rows[0]['clients']==[{'client':'192.0.2.0/24','options':['sync','rw','root_squash']},
        {'client':'198.51.100.0/24','options':['sync','ro']}]
    assert rows[1]['path']=='/other path' and rows[1]['clients'][0]['client']=='<world>'
    assert export_inventory('malformed')[1]


def test_acl_collection_reaches_canonical_and_semantic_exports_without_client_inference(monkeypatch,standard,settings):
    payload,_,complete=collect(monkeypatch,standard,settings,export_result={'rc':0,'stdout':EXPORTS})
    assert complete and len(payload['ansible_nfs_exports'])==2
    graph=snapshot(standard,settings,payload)
    host=next(iter(graph.hosts.values()))
    assert host.storage.exports['/data'].clients[0].client=='192.0.2.0/24'
    assert tuple(graph.semantic.nfs_exports['srv|/data'].allowed_clients)==('192.0.2.0/24','198.51.100.0/24')
