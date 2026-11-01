"""Explicit address display formats; retained observations are never modified."""

from ipaddress import ip_address, ip_interface


def ipv4_cidr(value):
    """Render address records, nested query collections and keyed address maps."""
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
                # Canonical Interface.addresses is keyed by IP; query
                # projections may instead return nested Address records.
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
