"""Keep export ACLs separate from observed mounts and monitoring descriptors."""
from test_ansible_gpu_inventory import collect, snapshot
from test_graph_enrichment import settings as settings  # noqa: PLC0414
from test_graph_enrichment import standard as standard  # noqa: PLC0414

from nerdush.discovery.nfs_exports import advertised_export_inventory, export_inventory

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


ADVERTISED='''Exports list on localhost:
/KVM 192.0.2.0/24,198.51.100.0/24
/KVM/vm 192.0.2.11
/KVM/iso Everyone
'''


def test_freebsd_advertised_exports_keep_client_selectors_without_inventing_options():
    rows,issues=advertised_export_inventory(ADVERTISED)
    assert not issues and len(rows)==3
    assert rows[0]['clients']==[{'client':'192.0.2.0/24','options_reported':False},
        {'client':'198.51.100.0/24','options_reported':False}]
    assert rows[2]['clients']==[{'client':'Everyone','options_reported':False}]
    assert all(row['read_method']=='showmount' for row in rows)
    assert not advertised_export_inventory(ADVERTISED.replace('Exports list on','Export list for'))[1]
    assert advertised_export_inventory('RPC: Program not registered')[1]


def test_linux_empty_exportfs_can_fall_back_to_showmount_without_losing_rows(monkeypatch,standard,settings):
    for reverse in (False,True):
        payload,_,complete=collect(monkeypatch,standard,settings,export_result={'rc':0,'stdout':''},
            advertised_result={'rc':0,'stdout':ADVERTISED},reverse=reverse)
        assert complete and len(payload['ansible_nfs_exports'])==3
        graph=snapshot(standard,settings,payload)
        record=graph.semantic.nfs_exports['srv|/KVM']
        assert record.read_method=='showmount' and tuple(record.allowed_clients)==('192.0.2.0/24','198.51.100.0/24')
        client=next(iter(graph.hosts.values())).storage.exports['/KVM'].clients[0]
        assert not client.options and client.options_reported is False


def test_freebsd_collection_uses_its_advertised_list_without_linux_exportfs(monkeypatch,standard,settings):
    payload,_,complete=collect(monkeypatch,standard,settings,system='FreeBSD',include_pci=False,
        advertised_result={'rc':0,'stdout':ADVERTISED})
    assert complete and len(payload['ansible_nfs_exports'])==3
    assert payload['_branch_complete']['storage.exports'] is True
