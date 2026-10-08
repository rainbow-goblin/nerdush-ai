"""Bounded, typed preservation of unmapped inventory evidence, never raw secrets.

Extension keys are source object paths, with JSON-pointer leaf paths. Sources
never overwrite one another, and omissions always make coverage explicit.
"""
from __future__ import annotations

import math
import re
from copy import deepcopy

def _limits(limits=None):
    """Resolve operational safety bounds from the single runtime config."""
    if limits is not None:
        return limits.model_dump() if hasattr(limits, "model_dump") else limits
    import os
    from pathlib import Path
    import yaml
    path = Path(os.environ.get("NERDUSH_CONFIG") or Path(__file__).resolve().parents[2] / "config.yml")
    values = yaml.safe_load(path.read_text())["topology"]["enrichment"]["extension_limits"]
    if set(values) != {"objects", "fields", "depth", "text"} or any(type(value) is not int or value <= 0 for value in values.values()):
        raise ValueError("invalid inventory extension bounds")
    return values


def _pointer(parts):
    return "/" + "/".join(str(part).replace("~", "~0").replace("/", "~1") for part in parts)


def _object(path, value, consumed=(), observed_at="", *, policy, limits):
    sensitive = re.compile(policy["sensitive_field_pattern"], re.I)
    fields, issues = {}, []
    def visit(item, parts, depth):
        pointer = _pointer(parts)
        if any(sensitive.search(str(part)) for part in parts):
            issues.append(f"sensitive field excluded at {pointer}")
            return
        if len(fields) >= limits["fields"] or depth > limits["depth"]:
            issues.append("inventory object safety limit reached")
            return
        if isinstance(item, dict):
            fields[pointer] = {"value_type": "map", "size": len(item)}
            for key, child in item.items():
                if not parts and key in consumed:
                    continue
                if not isinstance(key, str):
                    issues.append(f"non-string key excluded at {pointer}")
                    continue
                visit(child, (*parts, key), depth + 1)
        elif isinstance(item, (list, tuple)):
            fields[pointer] = {"value_type": "list", "size": len(item)}
            for index, child in enumerate(item):
                visit(child, (*parts, index), depth + 1)
        elif item is None:
            fields[pointer] = {"value_type": "null"}
        elif type(item) is bool:
            fields[pointer] = {"value_type": "bool", "boolean": item}
        elif type(item) is int:
            fields[pointer] = {"value_type": "int", "integer": item}
        elif type(item) is float and math.isfinite(item):
            fields[pointer] = {"value_type": "float", "number": item}
        elif isinstance(item, str):
            if len(item) > limits["text"]:
                issues.append(f"oversized string excluded at {pointer}")
            elif re.search(policy["sensitive_value_pattern"], item, re.I):
                issues.append(f"credential-like text excluded at {pointer}")
            else:
                fields[pointer] = {"value_type": "str", "text": item}
        else:
            issues.append(f"unsupported value type at {pointer}")
    visit(value, (), 0)
    for item in fields.values():
        item["observed_at"] = observed_at
    return {"source_path": path, "fields": fields, "complete": not issues,
            "issues": list(dict.fromkeys(issues))}


def capture(source, payload, declaration, observed_at, *, complete=True, standard=None, limits=None):
    """Preserve safe inventory objects; report all unadapted or unsafe roots."""
    limits = _limits(limits)
    policy = declaration.inventory_extensions
    sensitive = re.compile(policy["sensitive_field_pattern"], re.I)
    safe_fact = re.compile(policy["safe_fact_pattern"])
    objects, issues = {}, []
    profiles = declaration.normalization.get("profiles", {})
    def add(path, value, profile=None):
        if len(objects) >= limits["objects"]:
            issues.append("source object safety limit reached")
            return
        if sensitive.search(path):
            issues.append(f"sensitive object excluded: {path}")
            return
        # Preserve source values even when canonical conversion rejected them.
        # Only omit successfully mapped scalar fields with an identical value.
        consumed = set()
        if profile:
            from .normalization import normalize
            spec = profiles.get(profile, {})
            kind = next(iter(spec.get("kinds", [])), None)
            mapped = normalize(value, kind, declaration, source=profile).value if kind and isinstance(value, dict) else {}
            for field, rule in spec.get("fields", {}).items():
                for name in rule.get("from", []):
                    if "." not in name and name in value and field in mapped and type(value[name]) is type(mapped[field]) and value[name] == mapped[field]:
                        consumed.add(name)
        record = _object(path, value, consumed, None if source == "checkmk" else observed_at, policy=policy, limits=limits)
        record["complete"] = record["complete"] and complete
        if len(record["fields"]) > 1 or record["issues"] or not isinstance(value, dict) or not value:
            objects[path] = record
    if not isinstance(payload, dict):
        issues.append("source payload is not an inventory object")
    elif source == "checkmk":
        known = policy["checkmk_profiles"]
        def walk(node, parts):
            if not isinstance(node, dict):
                return
            path = "/".join(parts)
            pairs = (node.get("Attributes") or {}).get("Pairs")
            if isinstance(pairs, dict):
                add(path + "/attributes", pairs, known.get(path))
            rows = (node.get("Table") or {}).get("Rows")
            if isinstance(rows, list):
                for index, row in enumerate(rows):
                    add(f"{path}/rows/{index}", row)
            for name, child in (node.get("Nodes") or {}).items():
                walk(child, (*parts, name))
        for root, node in (payload.get("Nodes") or {}).items():
            if root in policy["checkmk_roots"]:
                walk(node, (root,))
            else:
                issues.append(f"unsupported inventory root: {root}")
    else:
        interface_facts = {"ansible_" + str(name).replace("-", "_") for name in payload.get("ansible_interfaces", [])}
        source_spec = (standard or {}).get("sources", {}).get(source, {})
        roots = {spec.get("from", "").split(".")[0] for spec in source_spec.get("projections", {}).values()}
        for name, value in payload.items():
            if name.startswith("_"):
                continue
            if sensitive.search(name):
                issues.append(f"sensitive inventory root excluded: {name}")
            elif name in roots or name in interface_facts or safe_fact.fullmatch(name) or name in policy["additional_source_roots"].get(source, []):
                add(name, value)
            else:
                issues.append(f"unsupported inventory root: {name}")
    capture_complete = complete
    complete = complete and not issues and all(obj["complete"] for obj in objects.values())
    return {"source": source, "observed_at": None if source == "checkmk" else observed_at, "attempted_at": observed_at,
            "state": "ok" if complete else "partial", "complete": complete, "capture_complete": capture_complete,
            "objects": objects, "issues": list(dict.fromkeys(issues))}


def retain(current, previous, declaration=None):
    """Keep source/object collisions separate, preserving original capture times."""
    if declaration is None:
        from .merge import default_declaration
        declaration = default_declaration()
    identities = declaration.inventory_extensions["identity_fields"]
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
            if not current.get("capture_complete", False) or "source object safety limit reached" in current["issues"]:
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
