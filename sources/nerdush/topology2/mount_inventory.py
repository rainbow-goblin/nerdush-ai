"""Parse Linux mountinfo into filesystem observations without inferring disk membership."""
from __future__ import annotations

import re


def parse_mountinfo(text):
    """Retain the reported target, filesystem and source; ignore mount options."""
    def unescape(value):
        return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value)
    rows = []
    for line in text.splitlines():
        left, separator, right = line.partition(" - ")
        head, tail = left.split(), right.split()
        if not separator or len(head) < 6 or len(tail) < 2:
            continue
        rows.append({"mount": unescape(head[4]), "fstype": unescape(tail[0]),
                     "device": unescape(tail[1]), "mounted": True})
    return rows


def filesystem_rows(setup, observed=None):
    """Use mountinfo coverage; attach setup capacity only to the same exact record."""
    setup = [row for row in setup or [] if isinstance(row, dict)]
    if observed is None:
        rows = [{**row, "mounted": True} for row in setup if row.get("mount")]
    else:
        supplements = {(row.get("mount"), row.get("device"), row.get("fstype")): row for row in setup}
        rows = [{**supplements.get((row["mount"], row["device"], row["fstype"]), {}), **row}
                for row in observed]
    for row in rows:
        # ZFS reports snapshot sources as dataset@snapshot, independently of
        # their mount location. Keep every record, including these snapshots.
        if row.get("fstype") == "zfs" and isinstance(row.get("device"), str):
            row["is_snapshot"] = "@" in row["device"]
    return rows
