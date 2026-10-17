"""Typed preservation of unmapped inventory evidence, never raw secrets.

Extension keys are source object paths, with JSON-pointer leaf paths. Sources
never overwrite one another, and omissions always make coverage explicit.
"""
from __future__ import annotations

import math
import re
from copy import deepcopy


def _excluded(source, path, policy):
    """Match intentionally omitted source roots and all their descendants."""
    return any(path == root or path.startswith(root + "/")
               for root in policy.get("excluded_source_roots", {}).get(source, []))


def _without_excluded(capture, policy):
    """Remove retired source objects before any previous-generation fallback."""
    if capture is None:
        return None
    result = dict(capture)
    source = result["source"]
    result["objects"] = {key: obj for key, obj in result.get("objects", {}).items()
                         if not _excluded(source, key, policy)
                         and not _excluded(source, obj["source_path"], policy)}
    return result


def _pointer(parts):
    """Escape source field names, retaining the established root marker."""
    return "/" + "/".join(str(part).replace("~", "~0").replace("/", "~1") for part in parts)


def _object(path, value, observed_at="", *, policy, safe_fields=()):
    """Preserve every supported leaf iteratively, with exact source types."""
    sensitive = re.compile(policy["sensitive_field_pattern"], re.IGNORECASE)
    fields, issues = {}, []
    pending = [(value, ())]
    while pending:
        item, parts = pending.pop()
        pointer = _pointer(parts)
        if any(sensitive.search(str(part)) and str(part) not in safe_fields for part in parts):
            issues.append(f"sensitive field excluded at {pointer}")
            continue
        if isinstance(item, dict):
            fields[pointer] = {"value_type": "map", "size": len(item)}
            children = []
            for key, child in item.items():
                if not isinstance(key, str):
                    issues.append(f"non-string key excluded at {pointer}")
                    continue
                children.append((child, (*parts, key)))
            pending.extend(reversed(children))
        elif isinstance(item, (list, tuple)):
            fields[pointer] = {"value_type": "list", "size": len(item)}
            pending.extend((item[index], (*parts, index)) for index in range(len(item) - 1, -1, -1))
        elif item is None:
            fields[pointer] = {"value_type": "null"}
        elif type(item) is bool:
            fields[pointer] = {"value_type": "bool", "boolean": item}
        elif type(item) is int:
            fields[pointer] = {"value_type": "int", "integer": item}
        elif type(item) is float and math.isfinite(item):
            fields[pointer] = {"value_type": "float", "number": item}
        elif isinstance(item, str):
            if re.search(policy["sensitive_value_pattern"], item, re.IGNORECASE):
                issues.append(f"credential-like text excluded at {pointer}")
            else:
                fields[pointer] = {"value_type": "str", "text": item}
        else:
            issues.append(f"unsupported value type at {pointer}")
    for item in fields.values():
        item["observed_at"] = observed_at
    return {"source_path": path, "fields": fields, "complete": not issues,
            "issues": list(dict.fromkeys(issues))}


def capture(source, payload, declaration, observed_at, *, complete=True, standard=None):
    """Preserve selected evidence; intentional omissions are not coverage gaps."""
    source_spec = (standard or {}).get("sources", {}).get(source, {})
    source_format = source_spec.get("source_format", source)
    policy = declaration.inventory_extensions
    sensitive = re.compile(policy["sensitive_field_pattern"], re.IGNORECASE)
    safe_fact = re.compile(policy["safe_fact_pattern"])
    declared_selection = source_spec.get("raw_selection") == "declared"
    branch_complete = payload.get("_branch_complete", {}) if isinstance(payload, dict) else {}
    branch_issues = payload.get("_branch_issues", {}) if isinstance(payload, dict) else {}
    objects, issues = {}, []
    def add(path, value):
        """Attach the complete supported source object without numeric quotas."""
        if _excluded(source, path, policy):
            return
        if sensitive.search(path):
            issues.append(f"sensitive object excluded: {path}")
            return
        paths = [destination for destination, projection in source_spec.get("projections", {}).items()
                 if projection.get("from", "").split(".")[0] == path]
        object_complete = (complete and all(branch_complete.get(name, True) for name in paths)
                           and not any(branch_issues.get(name, []) for name in paths))
        if not object_complete and value in ({}, []):
            # A failed branch has no fresh empty-inventory evidence. Keep the
            # prior safe capture independently of successful sibling reads.
            return
        # Capture exact safe source evidence before reconciliation. Equality to
        # a source projection does not prove the final canonical winner keeps it.
        record = _object(path, value, None if source_format == "checkmk" else observed_at, policy=policy,
                         safe_fields=source_spec.get("safe_raw_fields", ()))
        record["complete"] = record["complete"] and object_complete
        if len(record["fields"]) > 1 or record["issues"] or not isinstance(value, dict) or not value:
            objects[path] = record
    if not isinstance(payload, dict):
        issues.append("source payload is not an inventory object")
    elif source_format == "checkmk":
        def walk(node, parts):
            """Traverse the source tree without a depth cap or recursive calls."""
            pending = [(node, parts)]
            while pending:
                current, location = pending.pop()
                if not isinstance(current, dict):
                    continue
                path = "/".join(location)
                pairs = (current.get("Attributes") or {}).get("Pairs")
                if isinstance(pairs, dict):
                    add(path + "/attributes", pairs)
                rows = (current.get("Table") or {}).get("Rows")
                if isinstance(rows, list):
                    for index, row in enumerate(rows):
                        add(f"{path}/rows/{index}", row)
                children = list((current.get("Nodes") or {}).items())
                pending.extend((child, (*location, name)) for name, child in reversed(children))
        for root, node in (payload.get("Nodes") or {}).items():
            if _excluded(source, root, policy):
                continue
            if root in policy["checkmk_roots"]:
                walk(node, (root,))
            else:
                issues.append(f"unsupported inventory root: {root}")
    else:
        interface_facts = {"ansible_" + str(name).replace("-", "_") for name in payload.get("ansible_interfaces", [])}
        source_spec = (standard or {}).get("sources", {}).get(source, {})
        roots = {spec.get("from", "").split(".")[0] for spec in source_spec.get("projections", {}).values()}
        for name, value in payload.items():
            if name.startswith("_") or _excluded(source, name, policy):
                continue
            if sensitive.search(name):
                if not declared_selection:
                    issues.append(f"sensitive inventory root excluded: {name}")
            elif name in roots or name in interface_facts or safe_fact.fullmatch(name) or name in policy["additional_source_roots"].get(source, []) or name in source_spec.get("raw_roots", []):
                add(name, value)
            else:
                if not declared_selection:
                    issues.append(f"unsupported inventory root: {name}")
    capture_complete = complete and all(branch_complete.values()) and not any(branch_issues.values())
    complete = capture_complete
    complete = complete and not issues and all(obj["complete"] for obj in objects.values())
    return {"source": source, "observed_at": None if source_format == "checkmk" else observed_at, "attempted_at": observed_at,
            "state": "ok" if complete else "partial", "complete": complete, "capture_complete": capture_complete,
            "objects": objects, "issues": list(dict.fromkeys(issues))}


def retain(current, previous, declaration=None):
    """Keep source/object collisions separate, preserving original capture times."""
    if declaration is None:
        from .merge import default_declaration
        declaration = default_declaration()
    policy = declaration.inventory_extensions
    current = _without_excluded(current, policy)
    previous = _without_excluded(previous, policy)
    identities = policy["identity_fields"]
    if current is None:
        result = deepcopy(previous)
        if result:
            result.update(state="partial", complete=False)
        return result
    if current["complete"] or not previous:
        return deepcopy(current)
    result = deepcopy(current)
    retained = False
    for key, obj in previous.get("objects", {}).items():
        if key not in result["objects"]:
            if not current.get("capture_complete", False):
                result["objects"][key] = deepcopy(obj)
                retained = True
        else:
            current_object = result["objects"][key]
            if current_object["complete"]:
                continue
            for path, value in obj.get("fields", {}).items():
                if path not in current_object["fields"]:
                    parts = path.split("/")[1:]
                    ancestors = ["/" + "/".join(parts[:index]) for index in range(len(parts))]
                    incompatible = False
                    for ancestor in ancestors:
                        current_parent = current_object["fields"].get(ancestor)
                        old_parent = obj["fields"].get(ancestor)
                        if current_parent and (current_parent["value_type"] not in {"map", "list"}
                                or old_parent and current_parent["value_type"] != old_parent["value_type"]):
                            incompatible = True
                            break
                        if any(current_object["fields"].get(ancestor.rstrip("/") + "/" + identity)
                               and obj["fields"].get(ancestor.rstrip("/") + "/" + identity)
                               and {k: v for k, v in current_object["fields"][ancestor.rstrip("/") + "/" + identity].items() if k != "observed_at"}
                               != {k: v for k, v in obj["fields"][ancestor.rstrip("/") + "/" + identity].items() if k != "observed_at"}
                               for identity in identities):
                            incompatible = True
                            break
                    if incompatible:
                        current_object["issues"].append("earlier fields not attached across changed object type or identity")
                    else:
                        current_object["fields"][path] = deepcopy(value)
                        retained = True
            current_object["complete"] = False
            current_object["issues"] = [*current_object.get("issues", []), "partial capture retains earlier source fields"]
    # Mixed-time source capture must not pretend all leaves were refreshed.
    if retained:
        result["observed_at"] = previous.get("observed_at")
        result["issues"] = [*result["issues"], "partial capture retains earlier source evidence"]
    return result

