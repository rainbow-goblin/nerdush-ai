"""Keep only explicit Linux link relationships from structured iproute2 output."""

from __future__ import annotations


def merge_link_inventory(facts: dict, rows: object) -> None:
    """Enrich existing interface facts by exact local names and unique ifindices.

    Invalid or unrelated link rows do not create interface identities. Bridge
    membership includes guest taps in retained evidence; presentation chooses
    which members are useful in an ordinary overview.
    """
    if not isinstance(rows, list):
        return
    known = set(facts.get("ansible_interfaces", []))
    indices: dict[int, set[str]] = {}
    for row in rows:
        if isinstance(row, dict) and row.get("ifname") in known:
            index = row.get("ifindex")
            if type(index) is int and index > 0:
                indices.setdefault(index, set()).add(row["ifname"])

    def exact_name(value: object) -> str | None:
        if isinstance(value, str) and value in known:
            return value
        if type(value) is int and len(indices.get(value, ())) == 1:
            return next(iter(indices[value]))
        return None

    attachments: dict[str, set[str]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = row.get("ifname")
        if not isinstance(name, str) or name not in known:
            continue
        fact = facts.get("ansible_" + name.replace("-", "_"))
        if not isinstance(fact, dict):
            continue
        info = row.get("linkinfo")
        kind = info.get("info_kind") if isinstance(info, dict) else None
        if kind in {"bridge", "vlan"}:
            fact["type"] = kind
        if kind == "vlan":
            detail = info.get("info_data")
            tag = detail.get("id") if isinstance(detail, dict) else None
            if type(tag) is int and 1 <= tag <= 4094:
                fact["vlan_id"] = tag
            parent = exact_name(row.get("link_index")) or exact_name(row.get("link"))
            if parent and parent != name:
                fact["parent"] = parent
        master = exact_name(row.get("master"))
        if master and master != name:
            fact["master"] = master
            attachments.setdefault(master, set()).add(name)

    for master, members in attachments.items():
        fact = facts.get("ansible_" + master.replace("-", "_"))
        if not isinstance(fact, dict) or fact.get("type") != "bridge":
            continue
        reported = fact.get("interfaces")
        retained = [item for item in reported if isinstance(item, str)] if isinstance(reported, list) else []
        fact["interfaces"] = [*retained, *(item for item in sorted(members) if item not in retained)]
