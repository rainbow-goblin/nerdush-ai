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
    return [{"path": path, "clients": clients, "read_method": "exportfs"} for path, clients in exports.items()], list(dict.fromkeys(issues))


def advertised_export_inventory(text):
    """Read Linux/FreeBSD showmount -e output, keeping advertised selectors.

    mountd does not report per-client export options. Their absence is retained
    instead of assigning options from another path or guessing open access.
    """
    rows, issues, header = {}, [], False
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if re.match(r"(?i)^exports? list (?:for|on)\s+.+:", line):
            header = True
            continue
        if not header:
            issues.append("unrecognized showmount export header")
            continue
        match = re.fullmatch(r"(/\S*)\s+(.+)", line)
        if match is None:
            issues.append("unparsed advertised NFS export")
            continue
        path = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), match[1])
        text_clients = match[2].strip()
        clients = [text_clients] if text_clients.casefold() in {"everyone", "(everyone)", "all hosts"} else re.split(r"[,\s]+", text_clients)
        selected = rows.setdefault(path, [])
        for client in clients:
            entry = {"client": client, "options_reported": False}
            if client and entry not in selected:
                selected.append(entry)
    if not header:
        issues.append("showmount export list is unavailable")
    return [{"path": path, "clients": clients, "read_method": "showmount"} for path, clients in rows.items()], list(dict.fromkeys(issues))
