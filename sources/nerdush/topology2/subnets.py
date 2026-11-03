"""Read interface prefixes without promoting every local link into a network."""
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


def network_domain(snapshot, host=None, interface=None):
    """Read explicit routing context without inferring it from an address."""
    return (member(interface, "network_domain_id") or member(host, "network_domain_id")
            or member(snapshot, "network_domain_id"))


def scoped_subnets(snapshot, host=None, interface=None):
    domain = network_domain(snapshot, host, interface)
    reference = member(interface, "network_id")
    for key, subnet in snapshot.subnets.items():
        if domain is None and member(snapshot, "organization") is not None:
            # A direct configured reference may bind an interface even when
            # routing context was not reported. An IP prefix alone cannot.
            if key != reference:
                continue
        elif member(subnet, "network_domain_id") != domain:
            continue
        yield key, subnet


def materialize(snapshot, declaration, *, cancel=None):
    """Retain only configured network roots in the public subnet catalogue.

    Interface addresses remain queryable on their owner (and in source patches).
    Operator networks come from network_discovery.networks. Old discovered
    roots in a restored dump are removed too: they have no source identity that
    can distinguish a Docker bridge from a configured external network.
    """
    from .indexes import check_cancel

    if 'subnets' not in declaration.kinds['Snapshot']['fields'] or 'Subnet' not in declaration.kinds:
        return {}
    result = {key: record for key, record in snapshot.subnets.items()
              if member(record, 'declaration') == 'configured'
              or member(record, 'native_id') and member(record, 'network_domain_id')}
    check_cancel(cancel)
    snapshot.subnets = result
