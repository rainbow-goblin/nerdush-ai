"""Compare declared source representations without hiding actual disagreements."""
from __future__ import annotations

import re
from fnmatch import fnmatchcase
from uuid import UUID


def equivalent(left, right, path, policy, left_source=None, right_source=None):
    """Execute narrow YAML equivalence rules; never infer equality from age.

    SMBIOS UUIDs can encode the first three UUID components in either byte
    order. Compare the complete 128 bits under that exact transformation;
    other UUID changes and every non-UUID identity remain contradictions.
    Numeric release prefixes are compatible descriptions of differing detail,
    whereas diverging components (12.1 vs 12.2) remain a conflict.
    """
    if left == right:
        return True
    field = path.rsplit(".", 1)[-1]
    for rule in policy.get("equivalence", []):
        if field != rule["field"] or (rule.get("path") and rule["path"] != path):
            continue
        if rule.get("path_pattern") and not fnmatchcase(path, rule["path_pattern"]):
            continue
        op = rule["op"]
        if isinstance(left, str) and isinstance(right, str):
            if op == "normalized_text":
                first, second = left, right
                for step in rule["substitutions"]:
                    first = re.sub(step["pattern"], step["replace"], first)
                    second = re.sub(step["pattern"], step["replace"], second)
                if first.strip() and first.strip().casefold() == second.strip().casefold():
                    return True
            if op == "casefold" and left.casefold() == right.casefold():
                return True
            if op == "uuid_byte_order":
                try:
                    first, second = UUID(left), UUID(right)
                    if first.int not in {0, (1 << 128) - 1} and first.bytes == second.bytes_le:
                        return True
                except ValueError:
                    pass
            if op == "version_prefix":
                versions = [re.fullmatch(r"(\d+(?:\.\d+)*)(-(?:RELEASE|STABLE|CURRENT)(?:-p\d+)?)?", value)
                            for value in (left, right)]
                if all(versions) and not (versions[0][2] and versions[1][2] and versions[0][2] != versions[1][2]):
                    first, second = versions[0][1].split("."), versions[1][1].split(".")
                    if first[:min(len(first), len(second))] == second[:min(len(first), len(second))]:
                        return True
            if op == "product_family" and not (re.search(r"\d", left) and re.search(r"\d", right)) and any(re.fullmatch(pattern, left, re.IGNORECASE)
                    and re.fullmatch(pattern, right, re.IGNORECASE) for pattern in rule["patterns"]):
                return True
        if op == "quantized" and type(left) is int and type(right) is int:
            resolution, source = rule["resolution"], rule["coarser_source"]
            if ((left_source == source and left % resolution == 0)
                    or (right_source == source and right % resolution == 0)) and left // resolution == right // resolution:
                return True
    return False
