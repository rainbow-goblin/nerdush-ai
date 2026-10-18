"""Shared address-family policy for normalized inventory and DNS acquisition."""
from ipaddress import ip_address, ip_interface


def is_ipv6(value):
    """Recognize an actual IPv6 address/prefix, never arbitrary colon text."""
    if not isinstance(value, str) or ":" not in value:
        return False
    try:
        return (ip_interface(value) if "/" in value else ip_address(value)).version == 6
    except ValueError:
        return False


def allowed(value, ipv6):
    """An explicit operator policy disables IPv6 without rejecting IPv4."""
    return ipv6 or not is_ipv6(value)
