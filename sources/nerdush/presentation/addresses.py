"""Explicit address display formats; retained observations are never modified."""

from ipaddress import ip_address, ip_interface


def ipv4_cidr(value):
    """Render typed addresses and collection projections without inventing masks."""
    items = [value]
    result = []
    while items:
        item = items.pop()
        if item is None:
            continue
        if isinstance(item, (list, tuple)):
            items.extend(reversed(item))
            continue
        prefix = None
        if isinstance(item, dict):
            if not any(key in item for key in ("ip", "address", "key")):
                # Canonical collections are keyed by IP; retain their order.
                for address, properties in reversed(list(item.items())):
                    if not isinstance(properties, dict):
                        raise ValueError("address map entries require records")
                    items.append({"ip": address, "prefix": properties.get("prefix")})
                continue
            if isinstance(item.get("properties"), dict) and item.get("label") == "Address":
                prefix, item = item["properties"].get("prefix"), item.get("key")
            else:
                prefix = item.get("prefix")
                item = item.get("ip", item.get("address", item.get("key")))
                if isinstance(item, (list, tuple, dict)):
                    if prefix is not None:
                        raise ValueError("a collection cannot have a shared address prefix")
                    items.append(item)
                    continue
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
