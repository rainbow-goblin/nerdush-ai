"""Publish source-owned graph records and derive compatibility diagnostic views.

Working tables exist only during construction. Once sealed, source patches,
coverage and resolution records are the sole retained observation storage.
"""
from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace

from .class_factory import factory_for
from .enrichment_projection import BranchObservation, get_path as get_path, put_path
from .records import from_mapping, to_mapping


def canonical(source):
    """Preserve the historical Checkmk spelling at the compatibility boundary."""
    return "check_mk" if source == "checkmk" else source


def owner_key(snapshot, record):
    """Use a canonical owner address for lineage, never an ambiguous name."""
    asset = getattr(record, 'asset', None)
    if asset is not None:
        return asset
    return next((f'monitoring_targets:{key}' for key, target in getattr(snapshot, 'monitoring_targets', {}).items()
                 if target is record), None)


def compatibility_keys(snapshot):
    """Keep unique legacy names; collisions retain each canonical owner."""
    records = [*snapshot.hosts.values(), *getattr(snapshot, 'monitoring_targets', {}).values()]
    counts = {}
    for record in records:
        counts[record.name] = counts.get(record.name, 0) + 1
    return {id(record): record.name if counts[record.name] == 1 else owner_key(snapshot, record)
            for record in records}


def restore(record):
    """Reconstruct safe typed raw values for legacy diagnostic report consumers."""
    fields = to_mapping(record).get("fields", {}) if record else {}
    values = {}
    for pointer, field in fields.items():
        kind = field["value_type"]
        value = ({} if kind == "map" else [None] * field.get("size", 0) if kind == "list"
                 else None if kind == "null" else field.get({"str": "text", "int": "integer",
                      "float": "number", "bool": "boolean"}[kind]))
        parts = tuple(part.replace("~1", "/").replace("~0", "~") for part in pointer[1:].split("/")) if pointer != "/" else ()
        values[parts] = value
    for parts in sorted(values, key=len):
        if not parts:
            continue
        parent = values.get(parts[:-1])
        if isinstance(parent, dict):
            parent[parts[-1]] = values[parts]
        elif isinstance(parent, list) and parts[-1].isdigit() and int(parts[-1]) < len(parent):
            parent[int(parts[-1])] = values[parts]
    return values.get(())


def origins_mapping(origins):
    """Keep nullable observation times in the existing provenance contract."""
    result = {}
    for path, origin in origins.items():
        row = to_mapping(origin)
        row.setdefault("observed_at", None)
        row.setdefault("attempted_at", None)
        if row.get("contributors"):
            row["contributors"] = list(origins_mapping({str(i): item for i, item in enumerate(origin.contributors)}).values())
        result["" if path == "$value" else path] = row
    return result


def record_origins(record, field):
    """Reuse selected-field provenance for canonical entities without a Host."""
    branches = getattr(getattr(record, "resolution", None), "branches", {})
    for branch, resolution in branches.items():
        for leaf, origin in origins_mapping(resolution.origins).items():
            path = ".".join(part for part in (("" if branch == "$record" else branch), leaf) if part)
            if not field or path == field or path.startswith(field + ".") or field.startswith(path + "."):
                yield from origin.get("contributors") or [origin]


def observations(snapshot):
    """Rebuild BranchObservation views from patches, without a retained second table."""
    result = {}
    keys = compatibility_keys(snapshot)
    for host in [*snapshot.hosts.values(), *snapshot.monitoring_targets.values()]:
        for source, evidence in host.sources.items():
            for branch, coverage in evidence.coverage.items():
                value = evidence.patch
                if branch != "$host":
                    for part in branch.split("."):
                        value = getattr(value, part, None) if value is not None else None
                record_factory = getattr(type(value), "_FACTORY", None)
                declaration = SimpleNamespace(kinds=record_factory.kinds) if record_factory else None
                value = to_mapping(value, declaration)
                if value is None:
                    value = {}
                if branch == "$host":
                    fields = {path.split(".")[0] for path in coverage.origins}
                    value = {name: item for name, item in value.items() if name in fields}
                result[(keys[id(host)], source, "" if branch == "$host" else branch)] = BranchObservation(
                    source, "" if branch == "$host" else branch, value, coverage.observed_at,
                    coverage.attempted_at, coverage.complete, list(coverage.issues), coverage.state,
                    origins_mapping(coverage.origins), coverage.coverage_only)
    return result


def origins(snapshot):
    """Expose the previous (host, branch) lookup as a derived provenance view."""
    keys = compatibility_keys(snapshot)
    return {(keys[id(host)], "" if branch == "$host" else branch): origins_mapping(record.origins)
            for host in snapshot.hosts.values() for branch, record in host.resolution.branches.items()}


def lldp(snapshot):
    """Expose source-owned LLDP retention state for a subsequent refresh."""
    keys = compatibility_keys(snapshot)
    return {(keys[id(host)], source): evidence.lldp for host in snapshot.hosts.values()
            for source, evidence in host.sources.items() if evidence.lldp}


def report(snapshot):
    """Derive the old report without maintaining another conflict store."""
    conflicts, sources, classification = [], [], []
    keys = compatibility_keys(snapshot)
    for host in [*snapshot.hosts.values(), *snapshot.monitoring_targets.values()]:
        for conflict in getattr(getattr(host, "resolution", None), "conflicts", ()):
            value = to_mapping(conflict)
            value.update(host=keys[id(host)], preferred=restore(conflict.preferred), other=restore(conflict.other))
            conflicts.append(value)
        for source, evidence in host.sources.items():
            sources.append({"host": keys[id(host)], "source": source, **to_mapping(evidence.metadata)})
        if getattr(getattr(host, "resolution", None), "classification", None):
            classification.append(restore(host.resolution.classification))
    return {"conflicts": conflicts, "sources": sources, "host_classification": classification}


def seal(snapshot, declaration, standard=None):
    """Move staged observations into generated records and release working tables."""
    from .extensions import _object
    factory = factory_for(declaration)
    staged = snapshot.inventory_observations
    retained_lldp = snapshot.inventory_lldp
    selected_origins = snapshot.inventory_origins
    diagnostics = snapshot.inventory_report
    states = {(row["host"], canonical(row["source"])): {key: value for key, value in row.items()
              if key not in {"host", "source"}} for row in diagnostics.get("sources", [])}
    owner_keys = compatibility_keys(snapshot)
    for host in snapshot.hosts.values():
        owner = owner_keys[id(host)]
        patches, coverage, captures = {}, {}, {}
        for source, raw in host.extensions.items():
            captures[canonical(source)] = raw
        for (name, source, branch), observation in staged.items():
            if name not in {owner, host.asset}:
                continue
            source = canonical(source)
            if observation.state == "not_applicable" or (branch and not declaration.path_applies(branch, host.platform)):
                # Final classification is authoritative, including late platform changes.
                coverage.setdefault(source, {})[branch] = {
                    "observed_at": None, "attempted_at": observation.attempted_at,
                    "complete": True, "state": "not_applicable", "issues": [],
                    "origins": {}, "coverage_only": False}
                continue
            if observation.state not in {"failed", "absent"}:
                patch = patches.setdefault(source, {})
                if branch and declaration.path_applies(branch, host.platform):
                    put_path(patch, branch, deepcopy(observation.value))
                elif not branch:
                    patch.update(deepcopy(observation.value))
            coverage.setdefault(source, {})[branch or "$host"] = {
                "observed_at": observation.observed_at, "attempted_at": observation.attempted_at,
                "complete": observation.complete, "state": observation.state, "issues": observation.issues,
                "origins": {path or "$value": origin for path, origin in observation.origins.items()},
                "coverage_only": observation.coverage_only}
        names = set(patches) | set(coverage) | set(captures) | {source for name, source in states if name in {owner, host.asset}}
        for source in sorted(names):
            metadata = states.get((host.asset, source), states.get((owner, source), {}))
            if not metadata and source in captures:
                raw = captures[source]
                metadata = {"state": raw.state, "observed_at": raw.observed_at, "attempted_at": raw.attempted_at}
            spec = (standard or {}).get("sources", {}).get(source, {})
            if spec.get("adapter"):
                metadata = {**metadata, "adapter": spec["adapter"]}
            value = {"patch": patches.get(source, {}), "coverage": coverage.get(source, {}), "metadata": metadata}
            if source in captures:
                value["raw"] = captures[source]
            evidence = from_mapping(factory.classes["SourceEvidence"], value)
            evidence.lldp = deepcopy(retained_lldp.get((host.asset, source), retained_lldp.get((owner, source), {})))
            host.sources[source] = evidence
        for (name, branch), selected in selected_origins.items():
            if name in {owner, host.asset} and (not branch or declaration.path_applies(branch, host.platform)):
                host.resolution.branches[branch or "$host"] = from_mapping(factory.classes["ResolutionBranch"], {"origins": {path or "$value": origin for path, origin in selected.items()}})
        for conflict in diagnostics.get("conflicts", []):
            if conflict.get("host") not in {owner, host.asset}:
                continue
            value = {key: item for key, item in conflict.items() if key in {"branch", "path", "source", "reason"}}
            for key in ("preferred", "other"):
                if key in conflict:
                    value[key] = _object(key, conflict[key], None, policy=declaration.inventory_extensions)
            host.resolution.conflicts.append(from_mapping(factory.classes["SourceConflict"], value))
        classification = next((row for row in diagnostics.get("host_classification", []) if row["host"] in {owner, host.asset}), None)
        if classification:
            host.resolution.classification = from_mapping(factory.classes["ExtensionObject"],
                _object("classification", classification, None, policy=declaration.inventory_extensions))
        host._extensions = None
    snapshot._inventory_observations = snapshot._inventory_origins = None
    snapshot._inventory_lldp = snapshot._inventory_report = None
