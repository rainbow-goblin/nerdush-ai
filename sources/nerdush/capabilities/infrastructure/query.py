"""Parameterized infrastructure queries over complete, source-attributed records."""

import asyncio
import json
import re
import socket
from typing import Literal
from pydantic import Field

from nerdush.contracts.base import FrozenValue, Text, canonical_json
from .hardware import sanitize_hardware_facts, select_fact_paths
from .extractors import PathRegistry, NORMALIZERS, HANDLERS
from .topology_views import resolve, search, neighborhood, changes


class Query(FrozenValue):
    selector: Text = Field(json_schema_extra={'x-nerdush-slot':{'kind':'asset_selector','entity_type':'fleet','max_tokens':1},
        'x-nerdush-bind':{'source':'target_id'}})
    operation: Literal['list','search','fields','compare','evidence','fleet_evidence','changes','history',
        'monitoring_overview','group','resolve','neighborhood','impact','unaccounted','discover'] = 'list'
    hosts: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()
    query: str = ''
    depth: int = Field(default=1,ge=1,le=3)
    relations: tuple[str, ...] = ()
    generation: str = ''
    network_id: str = ''
    stage: Literal['fping','fast','deep'] = 'fping'
    force_refresh: bool = False


def evidence(raw, paths):
    registry, result = PathRegistry(), []
    for host in raw['hosts']:
        data = {'found':True,'host':host,'services':[s for s in raw['services'] if s['host_name']==host['name']]}
        fields = {}
        for path in paths:
            bound = registry.bind(path)
            normalized, _ = NORMALIZERS[bound.spec.normalizer](data,(bound,))
            item = HANDLERS[bound.spec.extractor](normalized,bound.instances,path.rsplit('.',1)[-1])
            fields[path] = {'status':str(item.status),'value':item.value,'unit':item.unit,'reason':item.reason}
        result.append({'host':host['name'],'fields':fields})
    return result


class InfrastructureQueries:
    def __init__(self, domain, store, *, dns=None, retired_dns_zones=()):
        self.domain, self.store = domain, store
        self.dns = dns or resolve_dns
        self.retired_dns_zones = tuple(zone.casefold().strip('.') for zone in retired_dns_zones)

    async def resolve(self, graph, reference):
        name = reference.casefold().rstrip('.')
        if any(name==zone or name.endswith('.'+zone) for zone in self.retired_dns_zones):
            return {'status':'retired_dns_zone','node':None,'candidates':[],'generation':graph['generation']}
        result = resolve(graph,reference)
        if result['candidates'] or not re.fullmatch(r'[a-z0-9-]+(?:\.[a-z0-9-]+)+',name):
            return result
        try:
            addresses = await asyncio.wait_for(self.dns(name),5)
        except (OSError,TimeoutError):
            return result
        candidates = {}
        for address in addresses:
            found = resolve(graph,address)
            if found['status'] in {'verified','ambiguous'}:
                for node in found['candidates']:
                    if 'checkmk_livestatus' in node.get('sources',()) and not node.get('attributes',{}).get('unaccounted'):
                        candidates[node['id']] = node
        values = list(candidates.values())
        return {'status':'verified' if len(values)==1 else 'ambiguous' if values else 'not_found',
            'node':values[0] if len(values)==1 else None,'candidates':values,'generation':graph['generation'],
            'dns':{'query':name,'addresses':list(addresses),'authority':'joins_existing_checkmk_identity_only'}}

    def snapshot(self, tenant, generation=''):
        value = self.store.read(tenant,generation or None)
        if value is None:
            raise ValueError('topology_generation_unavailable')
        return value

    async def run(self, tenant, request):
        self.store.check(tenant)
        q = Query.model_validate_json(canonical_json(request))
        if q.selector != self.domain.fleet.target_id:
            raise ValueError('query_collection_identity_mismatch')
        if q.generation and q.operation not in {'list','search','fields','compare','resolve','neighborhood','impact','unaccounted'}:
            raise ValueError('operation_does_not_accept_generation')
        names = q.hosts or tuple(self.domain.assets)
        if len(set(names)) != len(names) or any(name not in self.domain.assets for name in names):
            raise ValueError('query_host_scope_mismatch')
        if q.operation in {'monitoring_overview','group','evidence','fleet_evidence'} or (q.operation in {'fields','compare'} and any(p.startswith('checkmk.') for p in q.paths)):
            if q.generation:
                raise ValueError('live_query_cannot_use_historical_generation')
            read_section = 'monitoring_overview' if q.operation == 'monitoring_overview' else 'overview'
            raw = await self.domain.checkmk.read(read_section,names)
            if q.operation == 'group':
                if q.query.startswith('monitoring.'):
                    return monitoring_groups(raw,q.query)
                # Real group membership; never derive groups from substrings in host names.
                groups = sorted({g for h in raw['hosts'] for g in h['groups']})
                grouped = [{'group':g,'hosts':[h['name'] for h in raw['hosts'] if g in h['groups']]} for g in groups
                    if not q.query or g.casefold() == q.query.casefold()]
                return {'source':'checkmk_livestatus','groups':grouped,'raw':raw}
            if q.operation != 'monitoring_overview':
                paths = q.paths or ('checkmk.host.state','checkmk.resources.summary')
                raw['records'], raw['paths'] = evidence(raw,paths), list(paths)
            return raw
        if q.operation == 'discover':
            if self.domain.discovery is None:
                raise ValueError('discovery_not_configured')
            return await self.domain.discovery.network.scan(tenant,network_id=q.network_id,stage=q.stage,force=q.force_refresh)
        if q.operation == 'history':
            return {'source':'topology_history','generations':self.store.history(tenant)}
        if q.operation == 'changes':
            history = self.store.history(tenant)
            if not history:
                raise ValueError('topology_generation_unavailable')
            return {'source':'topology_history',**changes(self.snapshot(tenant,history[1]['generation'])['graph'] if len(history)>1 else None,
                self.snapshot(tenant,history[0]['generation'])['graph'])}
        if q.operation in {'fields','compare'} and not q.generation:
            assets = self.domain.assets
        else:
            snapshot = self.snapshot(tenant,q.generation)
            graph = snapshot['graph']
            from .protocols import Asset
            assets = {a['name']:Asset(**a) for a in snapshot['assets']}
        if q.operation in {'fields','compare'}:
            if not q.paths:
                raise ValueError('hardware_paths_required')
            result = []
            for name in names:
                asset = assets.get(name)
                if asset is None or not asset.observed_at:
                    result.append({'host':name,'status':'unavailable','values':{},'observed_at':None})
                else:
                    facts = sanitize_hardware_facts(json.loads(asset.hardware))
                    result.append({'host':name,'status':'observed','observed_at':asset.observed_at,
                        'values':select_fact_paths(facts,q.paths),'facts':facts})
            return {'source':'inventory_snapshot','paths':list(q.paths),'results':result,'count':len(result),'generation':q.generation or None}
        if q.operation == 'resolve':
            result = await self.resolve(graph,q.query)
        elif q.operation in {'neighborhood','impact'}:
            resolved = await self.resolve(graph,q.query)
            result = neighborhood(graph,resolved['node']['id'],depth=q.depth,relations=q.relations,impact=q.operation=='impact') if resolved['node'] else {**resolved,'nodes':[],'edges':[]}
        elif q.operation == 'unaccounted':
            result = {'nodes':[n for n in graph['nodes'] if n['type']=='host' and n.get('attributes',{}).get('unaccounted')]}
        elif q.operation == 'search':
            result = {'nodes':search(graph,q.query), 'hardware':[
                {'host':a.name,'facts':sanitize_hardware_facts(json.loads(a.hardware)),'observed_at':a.observed_at}
                for a in assets.values() if (not q.hosts or a.name in names) and
                q.query.casefold() in canonical_search(a)]}
        else:
            selected = [n for n in graph['nodes'] if n['type'] in {'host','logical_object'}
                and (not q.hosts or n['name'] in names)]
            ids = {n['id'] for n in selected}
            result = {'hosts':selected,'dependencies':[e for e in graph['edges'] if e['from'] in ids or e['to'] in ids],
                'raw_graph':graph,'count':len(selected), 'hardware':[
                    {'host':a.name,'observed_at':a.observed_at,'facts':sanitize_hardware_facts(json.loads(a.hardware))}
                    for a in assets.values() if not q.hosts or a.name in names]}
        return {'source':'topology_snapshot','generation':graph['generation'],'observed_at':snapshot['observed_at'],
            'snapshot_status':snapshot['status'],'source_errors':snapshot['errors'],**result}


def canonical_search(asset):
    return json.dumps({'name':asset.name,'aliases':asset.aliases,'hardware':sanitize_hardware_facts(json.loads(asset.hardware))},ensure_ascii=False).casefold()


async def resolve_dns(name):
    values = await asyncio.get_running_loop().getaddrinfo(name,None,family=socket.AF_INET,type=socket.SOCK_STREAM)
    return tuple(sorted({value[4][0] for value in values}))


def monitoring_groups(raw,selector):
    supported = {'monitoring.host_state','monitoring.service_state','monitoring.problem_service',
        'monitoring.acknowledged','monitoring.downtime'}
    if selector not in supported:
        raise ValueError('unsupported_monitoring_selector')
    groups = {}
    def add(value,host,kind):
        group = groups.setdefault(value,{'value':value,'hosts':set(),'host_objects':0,'service_objects':0})
        group['hosts'].add(host)
        group[kind+'_objects'] += 1
    for kind,entries in (('host',raw['hosts']),('service',raw['services'])):
        for row in entries:
            host = row['name'] if kind=='host' else row['host_name']
            if selector=='monitoring.host_state' and kind=='host':
                add({0:'UP',1:'DOWN',2:'UNREACHABLE',3:'PENDING'}.get(row['state'],'UNKNOWN'),host,kind)
            elif selector=='monitoring.service_state' and kind=='service':
                add({0:'OK',1:'WARN',2:'CRIT',3:'UNKNOWN'}.get(row['state'],'UNKNOWN'),host,kind)
            elif selector=='monitoring.problem_service' and kind=='service' and row['state']!=0:
                add(row['description'],host,kind)
            elif selector=='monitoring.acknowledged' and row['acknowledged']:
                add('acknowledged',host,kind)
            elif selector=='monitoring.downtime' and row['scheduled_downtime_depth']:
                add('downtime',host,kind)
    return {'source':'checkmk_livestatus','selector':selector,
        'groups':[{**g,'host_count':len(g['hosts']),'hosts':sorted(g['hosts'])} for _,g in sorted(groups.items())],'raw':raw}
