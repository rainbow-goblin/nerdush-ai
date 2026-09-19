"""Full topology queries; identity is exact and impact requires causal edges."""

from collections import deque
import ipaddress
import re


def identity(value):
    text = str(value).strip().casefold()
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        compact = re.sub('[:.\\-]', '', text)
        return ':'.join(compact[i:i+2] for i in range(0,12,2)) if re.fullmatch('[0-9a-f]{12}',compact) else text


def aliases(node):
    attrs = node.get('attributes', {})
    values = [node['id'], node.get('name',''), *node.get('aliases',()), attrs.get('canonical_name',''), attrs.get('address','')]
    host_identity = attrs.get('identity', {})
    for key in ('ipv4','macs','aliases'):
        values.extend(host_identity.get(key, ()))
    values += [host_identity.get('product_uuid',''),host_identity.get('uuid','')]
    values += [attrs.get('mac',''),attrs.get('ipv4',''),attrs.get('ipv6','')]
    for key in ('addresses','macs','ipv4_addresses'):
        values += [v.get('address','') if isinstance(v,dict) else v for v in attrs.get(key,())]
    return {identity(v) for v in values if v}


def resolve(graph, reference):
    matched = [n for n in graph['nodes'] if identity(reference) in aliases(n)]
    # A MAC/IP on a physical interface identifies its canonical owner. It does
    # not turn an unaccounted observation into an independent authoritative host.
    owners = {n.get('attributes',{}).get('owner') for n in matched if n.get('type')=='interface'}
    matched += [n for n in graph['nodes'] if n['id'] in owners and n not in matched]
    authoritative = [n for n in matched if n.get('type') in {'host','logical_object'}
        and 'checkmk_livestatus' in n.get('sources',()) and not n.get('attributes',{}).get('unaccounted')]
    candidates = authoritative or matched
    return {'status':'verified' if len(candidates)==1 and authoritative else 'observed' if len(candidates)==1 else
        'ambiguous' if candidates else 'not_found', 'candidates':candidates,
        'node':candidates[0] if len(candidates)==1 else None, 'generation':graph['generation']}


def search(graph, query, types=()):
    query = query.casefold().strip()
    return [node for node in graph['nodes'] if (not types or node['type'] in types)
        and (not query or any(query in value for value in aliases(node)))]


def neighborhood(graph, reference, *, depth=1, relations=(), impact=False):
    if type(depth) is not int or not 1 <= depth <= 3:
        raise ValueError('topology_depth_outside_contract')
    result = resolve(graph,reference)
    if result['node'] is None:
        return {**result, 'nodes':[], 'edges':[]}
    root = result['node']['id']
    queue, visited, edges = deque([(root,0)]), {root}, {}
    while queue:
        current, level = queue.popleft()
        if level == depth:
            continue
        for edge in graph['edges']:
            if impact and not edge.get('causal') or relations and edge['relation'] not in relations:
                continue
            adjacent = None
            if impact:
                if edge['to'] == current:
                    adjacent = edge['from']
            elif edge['from'] == current:
                adjacent = edge['to']
            elif not edge.get('directed') and edge['to'] == current:
                adjacent = edge['from']
            if adjacent is not None:
                edges[edge['id']] = edge
                if adjacent not in visited:
                    visited.add(adjacent)
                    queue.append((adjacent,level+1))
    return {'generation':graph['generation'], 'root':root, 'depth':depth,
        'nodes':[n for n in graph['nodes'] if n['id'] in visited], 'edges':list(edges.values()),
        'causal_only':impact, 'truncated':False}


def changes(previous, current):
    if previous is None:
        return {'available':False, 'reason':'no_previous_generation'}
    result = {'available':True, 'from_generation':previous['generation'], 'to_generation':current['generation']}
    for kind in ('nodes','edges'):
        left, right = ({v['id']:v for v in graph[kind]} for graph in (previous,current))
        result[kind+'_added'] = [right[k] for k in sorted(right.keys()-left.keys())]
        result[kind+'_removed'] = [left[k] for k in sorted(left.keys()-right.keys())]
        # Observation timestamps alone are not topology changes.
        def stable(value):
            if isinstance(value,list):
                return [stable(v) for v in value]
            if isinstance(value,dict):
                return {k:stable(v) for k,v in value.items() if k not in {'first_seen','last_seen','observed_at'}}
            return value
        result[kind+'_changed'] = [{'before':left[k], 'after':right[k]} for k in sorted(left.keys()&right.keys()) if stable(left[k]) != stable(right[k])]
    return result
