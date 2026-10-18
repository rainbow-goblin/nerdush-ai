"""Explicit address display formats; retained observations are never modified."""

from ipaddress import ip_address, ip_interface


def ipv4_cidr(value):
    """Render declared string/{ip,prefix}/Address values without inventing masks."""
    items = value if isinstance(value, (list, tuple)) else [value]
    result = []
    for item in items:
        if item is None:
            continue
        prefix = None
        if isinstance(item, dict):
            if isinstance(item.get("properties"), dict) and item.get("label") == "Address":
                prefix, item = item["properties"].get("prefix"), item.get("key")
            else:
                prefix = item.get("prefix")
                item = item.get("ip", item.get("address", item.get("key")))
        if item is None:
            continue
        if not isinstance(item, str):
            raise ValueError("ipv4_cidr requires address strings or {ip,prefix} records")
        if "/" in item:
            address = ip_interface(item)
            if address.version == 4:
                result.append(str(address))
        else:
            address = ip_address(item)
            if address.version != 4:
                continue
            if prefix is None:
                result.append(str(address))
            else:
                if type(prefix) is not int:
                    raise ValueError("address prefix must be an integer")
                result.append(str(ip_interface(f"{address}/{prefix}")))
    return result
