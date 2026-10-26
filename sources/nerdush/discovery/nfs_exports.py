"""Parse Linux exportfs -v client selectors without inferring client ownership."""
from __future__ import annotations

import re


def export_inventory(text):
    """Keep each export/client/options declaration, including repeated paths."""
    exports, current, issues = {}, None, []
    for line in text.splitlines():
        if not line.strip():
            continue
        match = re.match(r"^(/\S*)\s*(.*)$", line)
        if match:
            current, value = match.groups()
            current = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), current)
            exports.setdefault(current, [])
        else:
            value = line.strip()
        if not value:
            continue
        client = re.fullmatch(r"(\S+)\(([^()]*)\)", value)
        if current is None or client is None:
            issues.append("unparsed NFS export declaration")
            continue
        record = {"client": client[1], "options": client[2].split(",") if client[2] else []}
        if record not in exports[current]:
            exports[current].append(record)
    if any(not clients for clients in exports.values()):
        issues.append("NFS export has no parsed client selectors")
    return [{"path": path, "clients": clients} for path, clients in exports.items()], list(dict.fromkeys(issues))
