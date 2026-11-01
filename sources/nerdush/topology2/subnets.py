"""Derive observed subnet records before indexing and reuse the edge operands."""
from ipaddress import ip_network

from .query_common import member


def interface_subnets(interface):
    """Yield only valid, explicitly observed address/prefix pairs."""
    for address, observation in (member(interface, 'addresses') or {}).items():
        prefix = member(observation, 'prefix')
        if type(prefix) is not int:
            continue
        try:
            cidr = str(ip_network(f'{address}/{prefix}', strict=False))
        except (ValueError, TypeError):
            continue
        yield address, prefix, cidr


def materialize(snapshot, declaration, *, cancel=None):
    """Keep independent root identities and add missing observed records.

    Remove only records owned by this derived projection. Independent root
    networks survive without Host observations, including discovered networks.
    """
    from .class_factory import factory_for
    from .indexes import check_cancel

    if 'subnets' not in declaration.kinds['Snapshot']['fields'] or 'Subnet' not in declaration.kinds:
        return {}
    result = dict(snapshot.subnets)
    previous = getattr(getattr(snapshot, 'indexes', None), 'observed_subnets', {})
    for key, record in previous.items():
        if result.get(key) is record:
            del result[key]
    known = {member(record, 'cidr') for record in result.values()}
    record_type = factory_for(declaration).classes['Subnet']
    observed = {}
    for host in snapshot.hosts.values():
        for interface in (member(member(host, 'network'), 'interfaces') or {}).values():
            check_cancel(cancel)
            for _, _, cidr in interface_subnets(interface):
                if cidr not in known:
                    key = cidr
                    while key in result:
                        key = 'observed:' + key
                    result[key] = record_type(cidr=cidr, declaration='discovered')
                    observed[key] = result[key]
                    known.add(cidr)
    snapshot.subnets = result
    return observed
