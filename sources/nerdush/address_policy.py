"""Shared address-family policy for normalized inventory and DNS acquisition."""
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_interface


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


def public_ip_address(value: str, *, ipv6: bool = True) -> IPv4Address | IPv6Address:
    """Require a single globally routable unicast address for external diagnostics."""
    try:
        address = ip_address(value)
    except ValueError as exc:
        raise ValueError("public_ip_required") from exc
    if isinstance(address, IPv6Address):
        if not ipv6:
            raise ValueError("ipv6_disabled")
        if address.scope_id is not None or address.ipv4_mapped or address.sixtofour or address.teredo:
            raise ValueError("public_ip_required")
    if not address.is_global or address.is_multicast or address.is_reserved:
        raise ValueError("public_ip_required")
    return address
