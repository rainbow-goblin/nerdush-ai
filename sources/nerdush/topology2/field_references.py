"""Lossless, schema-declared references behind historical record fields.

Bindings belong to an immutable record in one generation. They are not graph
fields, new evidence, or a global identity cache. Ordinary reads, dataclass
replacement and expanded serialization retain their existing public contract.
"""
from __future__ import annotations

from dataclasses import fields, is_dataclass, replace
from decimal import Decimal


def alias_paths(value):
    """Read one declared path or an ordered list of fallback paths."""
    return tuple(value) if isinstance(value, list) else (value,)


def path_value(value, path):
    """Read a declared sequence of record fields or exact mapping keys."""
    for part in path:
        if value is None:
            return None
        value = value.get(part) if isinstance(value, dict) else getattr(
            value, getattr(type(value), "_ALIASES", {}).get(part, part))
    return value


def group_target(target, group):
    """Pin the first present immutable owner in a compiled path group."""
    paths, selector = group
    for path in paths:
        owner = path_value(target, path)
        if not is_dataclass(owner) or not type(owner).__dataclass_params__.frozen:
            continue
        if selector is None or path_value(owner, (selector,)) not in (None, '', (), {}, []):
            return owner
    return None


def endpoint_matches(record, target, rule):
    """Check exact owner-local endpoint context and declared target role."""
    return target is not None and all(
        same_value(path_value(record, (field,)), path_value(target, (field,))) for field in rule['identity']
    ) and all(same_value(path_value(target, (field,)), value)
              for field, value in rule.get('target_values', {}).items())


def same_value(left, right):
    """Equality for storage sharing never coerces booleans, numbers or shapes."""
    if type(left) is not type(right):
        return False
    if is_dataclass(left):
        return all(same_value(getattr(left, f.name), getattr(right, f.name)) for f in fields(left))
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(same_value(v, right[k]) for k, v in left.items())
    if isinstance(left, (tuple, list)):
        return len(left) == len(right) and all(same_value(a, b) for a, b in zip(left, right))
    if isinstance(left, Decimal):
        return left.as_tuple() == right.as_tuple()
    if isinstance(left, float):
        return left.hex() == right.hex()
    if isinstance(left, (set, frozenset)):
        return len(left) == len(right) and all(any(same_value(a, b) for b in right) for a in left)
    return left == right


class ReferenceFields:
    """Keep alias metadata outside dataclass fields and every public serializer."""
    __slots__ = ("_storage_target", "_storage_mask")

    def __getattribute__(self, name):
        policy = object.__getattribute__(self, "_STORAGE_ALIASES")
        entry = policy.get(name)
        if entry is not None and object.__getattribute__(self, "_storage_mask") & entry[0]:
            group, field = entry[1]
            target = object.__getattribute__(self, "_storage_target")[group]
            return path_value(target, (field,))
        return object.__getattribute__(self, name)

    def __getstate__(self):
        """Preserve private slot bindings when copying a frozen slotted record."""
        return (tuple(object.__getattribute__(self, f.name) for f in fields(self)),
                self._storage_target, self._storage_mask)

    def __setstate__(self, state):
        """Restore raw slots; deepcopy's memo preserves shared target identity."""
        values, target, mask = state
        for f, value in zip(fields(self), values):
            object.__setattr__(self, f.name, value)
        object.__setattr__(self, "_storage_target", target)
        object.__setattr__(self, "_storage_mask", mask)


def bind_fields(record, target):
    """Return a referenced copy; independent values and old readers stay intact.

    Rebinding never changes a selected observation. If a canonical endpoint
    changes value, the old value is detached with its existing provenance;
    only the ordinary source merger may select a different observed value.
    """
    if not isinstance(record, ReferenceFields) or not is_dataclass(target):
        return record
    factory = type(record)._FACTORY
    declaration = factory.kinds[type(record).__name__]['storage_aliases']
    if (type(target) is not factory.classes[declaration['target']] or not all(
            same_value(path_value(record, (field,)), value)
            for field, value in declaration.get('when', {}).items())):
        return unbind_fields(record)
    policy = type(record)._STORAGE_ALIASES
    previous = object.__getattribute__(record, "_storage_mask")
    targets = tuple(group_target(target, group) for group in type(record)._STORAGE_GROUPS)
    # Pin immutable leaf owners, not the mutable Host/Hardware spine. An older
    # semantic view must retain its CPU/server record after a branch replacement.
    mask = 0
    for name, (bit, (group, field)) in policy.items():
        value = getattr(record, name)
        if targets[group] is not None and (
                value is not None and value not in ((), {}, [])
                and same_value(value, path_value(targets[group], (field,)))):
            mask |= bit
    retained = object.__getattribute__(record, "_storage_target")
    if mask == previous and retained is not None and all(a is b for a, b in zip(retained, targets)):
        return record
    if not mask and not previous:
        return record
    result = replace(record)
    object.__setattr__(result, "_storage_target", targets if mask else None)
    object.__setattr__(result, "_storage_mask", mask)
    for name, (bit, _path) in policy.items():
        if mask & bit:
            object.__setattr__(result, name, None)
    return result


def unbind_fields(record):
    """Materialize a detached record if its canonical endpoint disappeared."""
    return replace(record) if isinstance(record, ReferenceFields) and record._storage_mask else record


def compact_storage(snapshot, declaration, *, cancel=None):
    """Bind only configured canonical collections, never source patches/raw data."""
    from .indexes import check_cancel
    updates = {}
    for rule in declaration.storage_links:
        owners = updates.get(rule["owners"], getattr(snapshot, rule["owners"]))
        updated = None
        for key, owner in owners.items():
            check_cancel(cancel)
            result = compact_owner(owner, (rule,))
            if result is not owner:
                if updated is None:
                    updated = dict(owners)
                updated[key] = result
        if updated is not None:
            updates[rule["owners"]] = updated
    if declaration.kinds.get('DnsNameBinding', {}).get('storage_aliases', {}).get('target') == 'DnsResolution':
        from .dns_enrichment import compact_bindings
        owners = updates.get('hosts', snapshot.hosts)
        linked = compact_bindings(owners, snapshot.dns_resolutions, cancel=cancel)
        if linked is not owners:
            updates['hosts'] = linked
    check_cancel(cancel)
    for name, owners in updates.items():
        setattr(snapshot, name, owners)


def compact_owner(owner, rules):
    """Replace only changed source spines, preserving previously pinned records."""
    for rule in rules:
        source = path_value(owner, rule["source"].split("."))
        targets = path_value(owner, rule["target"].split("."))
        if not source:
            continue
        updated = None
        for key, record in source.items():
            target = targets.get(key) if targets else None
            same_identity = endpoint_matches(record, target, rule)
            linked = bind_fields(record, target) if same_identity else unbind_fields(record)
            if linked is not record:
                if updated is None:
                    updated = dict(source)
                updated[key] = linked
        if updated is not None:
            owner = replace_path(owner, rule["source"].split("."), updated)
    return owner


def replace_path(record, path, value):
    """Copy every parent, including mutable containers shared by old snapshots."""
    name = path[0]
    child = replace_path(getattr(record, name), path[1:], value) if len(path) > 1 else value
    return replace(record, **{name: child})


def bound_to(record, target):
    """Check a portable target against every actually referenced immutable leaf."""
    targets = record._storage_target
    return all(not record._storage_mask & bit or targets[group] is group_target(
        target, type(record)._STORAGE_GROUPS[group])
        for bit, (group, _field) in type(record)._STORAGE_ALIASES.values())


def _owner_rules(factory, owner):
    return factory.storage_owners.get(owner, ())


def compact_mapping(value, declaration):
    """Encode owner-local links once; standalone records expand safely.

    The default ``to_mapping`` remains the historical expanded representation.
    Only a whole owner supplies the context needed for portable references.
    """
    from .class_factory import factory_for
    factory = factory_for(declaration)

    def write(record, owner=None, rules=(), path=()):
        if is_dataclass(record) and not isinstance(record, type):
            own_rules = tuple(_owner_rules(factory, type(record).__name__))
            if own_rules:
                owner, rules, path = record, own_rules, ()
            aliases = {v: k for k, v in getattr(type(record), "_ALIASES", {}).items()}
            specs = declaration.kinds.get(type(record).__name__, {}).get("fields", {})
            linked, target_path = (), None
            if isinstance(record, ReferenceFields) and record._storage_mask and path:
                for rule in rules:
                    if tuple(rule["source"].split(".")) == path[:-1]:
                        candidate = (*rule["target"].split("."), path[-1])
                        if bound_to(record, path_value(owner, candidate)):
                            linked = tuple(name for name, (bit, _p) in type(record)._STORAGE_ALIASES.items()
                                           if record._storage_mask & bit)
                            target_path = candidate
                            break
            result = {}
            for f in fields(record):
                name = aliases.get(f.name, f.name)
                if name not in specs or name in linked:
                    continue
                content = getattr(record, f.name)
                if content is None or content in ((), {}, []) and not specs[name].get("required"):
                    continue
                result[name] = write(content, owner, rules, (*path, name))
            if linked:
                result["$field_aliases"] = {"target": list(target_path), "fields": list(linked)}
            return result
        if isinstance(record, dict):
            return {str(k): write(v, owner, rules, (*path, str(k))) for k, v in record.items()}
        if isinstance(record, (tuple, list, set)):
            return [write(v, owner, rules, (*path, str(i))) for i, v in enumerate(
                sorted(record) if isinstance(record, set) else record)]
        return record

    return write(value)


def expand_aliases(cls, value):
    """Validate and expand compact references before ordinary typed conversion.

    Paths are arrays of exact owner-local keys, so dots and slashes in device
    names never turn into traversal syntax. The input mapping is not mutated.
    """
    from .class_factory import RecordError, from_mapping
    factory = getattr(cls, "_FACTORY", None)
    if factory is None:
        return value
    rules = tuple(_owner_rules(factory, cls.__name__))
    if not rules:
        if "$field_aliases" in value:
            raise RecordError("field aliases require their declared owner context")
        return value
    entries = {}
    for rule in rules:
        collection = path_value(value, rule["source"].split("."))
        if isinstance(collection, dict):
            for key, record in collection.items():
                entries[(*rule["source"].split("."), key)] = rule, record
    resolved, visiting = {}, set()

    def resolve(path):
        if path in resolved:
            return resolved[path]
        if path in visiting:
            raise RecordError("cyclic field aliases")
        rule, record = entries.get(path, (None, path_value(value, path)))
        if not isinstance(record, dict):
            raise RecordError("field alias target is not a record")
        if "$field_aliases" not in record:
            return record
        if rule is None:
            raise RecordError("field alias is outside its declared source collection")
        metadata = record["$field_aliases"]
        if not isinstance(metadata, dict) or set(metadata) != {"target", "fields"}:
            raise RecordError("invalid field alias metadata")
        expected = (*rule["target"].split("."), path[-1])
        if not isinstance(metadata["target"], list) or metadata["target"] != list(expected):
            raise RecordError("field alias target must retain the owner and exact collection key")
        _, spec = factory.field_at(rule["source"], root=cls.__name__)
        kind = spec["type"].removeprefix("map[str -> ").removesuffix("]")
        allowed = factory.kinds[kind]["storage_aliases"]["fields"]
        names = metadata["fields"]
        if (not isinstance(names, list) or not names or any(not isinstance(n, str) for n in names)
                or len(set(names)) != len(names) or any(n not in allowed or n in record for n in names)):
            raise RecordError("invalid or conflicting field alias names")
        visiting.add(path)
        target = resolve(expected)
        target_kind = factory.kinds[kind]["storage_aliases"]["target"]
        typed_target = from_mapping(factory.classes[target_kind], target)
        expanded = {k: v for k, v in record.items() if k != "$field_aliases"}
        for name in names:
            paths = alias_paths(allowed[name])
            values = [path_value(typed_target, p.split('.')) for p in paths]
            expanded[name] = next((v for v in values if v not in (None, '', (), {}, [])), values[-1])
        if not all(same_value(expanded.get(n), target.get(n)) for n in rule["identity"]):
            raise RecordError("field alias endpoint identity context differs")
        if not all(same_value(path_value(typed_target, (n,)), v) for n, v in rule.get('target_values', {}).items()):
            raise RecordError("field alias target role differs")
        visiting.remove(path)
        resolved[path] = expanded
        return expanded

    result = value
    for path, (_rule, record) in entries.items():
        if not isinstance(record, dict) or "$field_aliases" not in record:
            continue
        expanded = resolve(path)
        if result is value:
            result = dict(value)
        current = result
        original = value
        for part in path[:-1]:
            if current.get(part) is original.get(part):
                current[part] = dict(current[part])
            current, original = current[part], original[part]
        current[path[-1]] = expanded
    return result
