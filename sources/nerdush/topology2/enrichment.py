"""Reconcile source observations before the graph's single branch write.

Source snapshots reuse canonical hardware forms and publish under Host.sources.
Every collector projects to the same canonical records, then the configured
priority fills gaps. Source failures preserve earlier observations and their
original timestamps; successful complete collections replace their own data.
"""
from __future__ import annotations

import asyncio
import logging
from copy import deepcopy, copy
from dataclasses import replace
from uuid import uuid4

from . import connection_inventory as connections
from .collectors import asset_of, host_lldp, inode, irows
from .enrichment_collectors import (
    BoundedSnmpService as BoundedSnmpService,
    collect_netconf as collect_netconf,
    collect_setup as collect_setup,
    load_standard,
    now,
    resolve_inventory,
)
from .enrichment_projection import BranchObservation, get_path, lldp_rows, project
from .merge import merge
from .model import Fragment
from .records import to_mapping
from .reconciliation import equivalent
from nerdush.discovery.acquisition_errors import safe_detail

logger = logging.getLogger(__name__)


def leaves(value, path=""):
    """Yield canonical leaf paths without flattening graph collection keys."""
    if isinstance(value, dict) and value:
        for key, item in value.items():
            yield from leaves(item, f"{path}.{key}".strip("."))
    else:
        yield path, value


def stamp(observation: BranchObservation) -> None:
    """Attach actual source capture metadata to each supplied canonical leaf."""
    if not observation.origins:
        observation.origins = {path: {"source": observation.source,
            "observed_at": observation.observed_at, "attempted_at": observation.attempted_at,
            "state": observation.state} for path, _ in leaves(observation.value)}


def supplement(primary, secondary, conflicts, path="", *, current_origins=None, other_origins=None, policy=None, scope=""):
    """Fill missing leaves; never combine two differently identified devices."""
    if policy is None:
        from .merge import default_declaration
        policy = default_declaration().normalization["reconciliation"]
    if isinstance(primary, dict) and isinstance(secondary, dict):
        identities = policy["identity_fields"]
        def identified(key):
            if primary.get(key) is None or secondary.get(key) is None:
                return True
            if equivalent(primary[key], secondary[key], key, policy):
                return True
            # Explicit identity aliases can attest to the same component while
            # its observed value differs (for example permanent/current MAC).
            # Leaf reconciliation still records the actual disagreement below.
            return any((primary.get(alias) is not None and equivalent(primary[alias], secondary[key], key, policy))
                       or (secondary.get(alias) is not None and equivalent(primary[key], secondary[alias], key, policy))
                       for alias in policy.get("identity_aliases", {}).get(key, []))
        if any(not identified(key) for key in identities):
            conflicts.append({"path": path, "reason": "component identity differs",
                              "preferred": deepcopy(primary), "other": deepcopy(secondary)})
            return deepcopy(primary)
        result = deepcopy(primary)
        for key, value in secondary.items():
            child = f"{path}.{key}".strip(".")
            role_upgrade = (key == "kind" and result.get(key) == "virtual"
                and value in policy.get("specific_interface_kinds", [])
                and primary.get("snmp_type") not in policy.get("explicit_interface_types", []))
            if key not in result or result[key] is None or role_upgrade:
                result[key] = deepcopy(value)
                if current_origins is not None:
                    for name, origin in (other_origins or {}).items():
                        if name == child or name.startswith(child + "."):
                            current_origins[name] = deepcopy(origin)
            else:
                result[key] = supplement(result[key], value, conflicts, child,
                    current_origins=current_origins, other_origins=other_origins, policy=policy, scope=scope)
        return result
    field = path.rsplit(".", 1)[-1]
    if field in policy.get("diagnostic_fields", []):
        return deepcopy(primary)
    fallback = policy.get("fallback_values", {}).get(field, [])
    if secondary in fallback:
        return deepcopy(primary)
    if primary in fallback and secondary is not None:
        if current_origins is not None and path in (other_origins or {}):
            current_origins[path] = deepcopy(other_origins[path])
        return deepcopy(secondary)
    if equivalent(primary, secondary, f"{scope}.{path}".strip("."), policy,
                  (current_origins or {}).get(path, {}).get("source"),
                  (other_origins or {}).get(path, {}).get("source")):
        return deepcopy(primary)
    if isinstance(primary, list) and isinstance(secondary, list) and path.endswith("lldp_neighbors"):
        result = deepcopy(primary) + [deepcopy(item) for item in secondary if item not in primary]
        if current_origins is not None and len(result) > len(primary):
            origin = current_origins.get(path, {})
            other = (other_origins or {}).get(path, {})
            origin["contributors"] = [*origin.get("contributors", [deepcopy(origin)]), deepcopy(other)]
            current_origins[path] = origin
        return result
    if primary not in (None, {}, []) and secondary not in (None, {}, []):
        conflicts.append({"path": path, "reason": "sources disagree",
                          "preferred": deepcopy(primary), "other": deepcopy(secondary)})
    return deepcopy(primary)


class EnrichmentPass:
    """One staged acquisition pass, independent of the currently published graph."""

    def __init__(self, standard, policy, plan=None, previous=None, *, declaration=None):
        """Keep only normalized retained observations and connection locators."""
        from .merge import default_declaration
        self.declaration = declaration or default_declaration()
        from .collector_registry import CollectorRegistry
        registry = CollectorRegistry(standard)
        policy = copy(policy)
        policy.source_priority = [registry.canonical(source) for source in policy.source_priority]
        self.backbone_source = next((name for name, spec in standard["sources"].items()
                                     if spec["phase"] == "static" and name in policy.source_priority), None)
        self.standard, self.policy, self.plan, self.previous = standard, policy, plan, previous
        self.observations = {}
        self.previous_observations = {key: deepcopy(value) for key, value in previous.inventory_observations.items()
                                      if key[1] in policy.source_priority} if previous else {}
        self.previous_lldp = {key: deepcopy(value) for key, value in previous.inventory_lldp.items()
                              if key[1] in policy.source_priority} if previous else {}
        self.lldp, self.aliases, self.classifications, self.conflicts, self.origins = {}, {}, {}, [], {}
        self.failures, self.source_states, self.replaced_hosts = {}, {}, set()
        self.selected = {target.name: target for target in plan.targets} if plan else {}
        self.runtime_before = None
        self.source_aliases = {}
        self.source_classifications = {}
        self.extension_captures = {}

    def classify(self, name):
        """Choose source classifications by the same configured observation priority."""
        choices = [self.source_classifications.get((name, source), ("unknown", "unknown"))
                   for source in self.policy.source_priority]
        self.classifications[name] = tuple(next((choice[index] for choice in choices
                                                if choice[index] != "unknown"), "unknown")
                                           for index in range(2))

    def add(self, name, source, payload, declaration, observed_at, *, complete=True):
        """Project acquired data and keep raw credentials/payloads out of state."""
        self.declaration = declaration
        from .extensions import capture
        self.extension_captures[(name, source)] = capture(source, payload, declaration,
            observed_at, complete=complete, standard=self.standard)
        classification = self.standard["classification"]
        platform = next((classification["platforms"].get(payload.get(field))
                         for field in classification["platform_fields"]
                         if payload.get(field) in classification["platforms"]), None)
        target = self.selected.get(name)
        platform = platform or (target.platform if target else "unknown")
        machine = "virtual" if payload.get(classification["virtualization_field"]) in classification["virtual_values"] else "unknown"
        self.source_classifications[(name, source)] = (platform, machine)
        self.classify(name)
        for observation in project(source, payload, self.standard, declaration,
                                   platform=platform, observed_at=observed_at, complete=complete):
            stamp(observation)
            self.observations[(name, source, observation.path)] = observation
        rows = lldp_rows(source, payload, self.standard)
        if rows is not None:
            self.lldp[(name, source)] = {"rows": rows, "observed_at": observed_at,
                                       "complete": payload.get("_branch_complete", {}).get("lldp", complete)}
        aliases = {payload.get(field) for field in self.standard["aliases"]
                   if isinstance(payload.get(field), str) and payload.get(field).strip()}
        self.aliases.setdefault(name, set()).update(aliases)
        self.source_aliases[(name, source)] = aliases
        source_complete = (complete and all(payload.get("_branch_complete", {}).values())
                           and not any(payload.get("_branch_issues", {}).values()))
        self.source_states[(name, source)] = {"state": "ok" if source_complete else "partial", "observed_at": observed_at,
                                              "attempted_at": observed_at}
        digest_path = self.standard["sources"][source].get("content_hash_path")
        if digest_path and get_path(payload, digest_path):
            self.source_states[(name, source)]["content_hash"] = get_path(payload, digest_path)

    def candidate_rows(self, raw):
        """Add declared unmonitored candidates without fabricating Checkmk fields."""
        rows = dict(raw.hosts)
        for name, target in self.selected.items():
            if not target.monitored:
                rows[name] = {"_inventory_only": True}
        return rows

    def remember(self, name, fragment):
        """Record Checkmk projection separately from its unknown inventory age."""
        if self.backbone_source is not None and fragment.value is not None and fragment.state in {"ok", "partial"}:
            observation = BranchObservation(self.backbone_source, fragment.path, deepcopy(fragment.value), None,
                fragment.observed_at, fragment.state == "ok", [fragment.reason] if fragment.reason else [], fragment.state)
            from .class_factory import factory_for
            target = factory_for(self.declaration).branch_types.get(fragment.path)
            if target and fragment.missing_fields:
                gap = f"{target.__name__}: fields absent: {', '.join(fragment.missing_fields)}"
                observation.coverage_only = fragment.reason == gap
                if observation.coverage_only:
                    observation.issues = []
            stamp(observation)
            self.observations[(name, self.backbone_source, fragment.path)] = observation

    def not_applicable(self, name, source, path, attempted_at):
        """Record a schema exclusion without values, missing-field errors or retention."""
        if source is None:
            return
        key = (name, source, path)
        self.observations[key] = BranchObservation(source, path, {}, None,
            attempted_at, True, [], "not_applicable")
        self.previous_observations.pop(key, None)

    def _source(self, name, source, path):
        """Retain prior fields only when this source's current branch is incomplete."""
        key = (name, source, path)
        current = self.observations.get(key)
        previous = self.previous_observations.get(key) if name not in self.replaced_hosts else None
        # Compare parent and independently refreshable child observations at
        # the same scope before applying source priority.
        def parent_observation(observations):
            parts = path.split(".")
            for length in range(len(parts) - 1, 0, -1):
                parent = observations.get((name, source, ".".join(parts[:length])))
                if parent is not None:
                    suffix = ".".join(parts[length:])
                    value = get_path(parent.value, suffix)
                    if value is not None:
                        prefix = suffix + "."
                        return replace(parent, path=path, value=deepcopy(value), origins={
                            ("" if field == suffix else field.removeprefix(prefix)): deepcopy(origin)
                            for field, origin in parent.origins.items() if field == suffix or field.startswith(prefix)})
            return None
        if current is None:
            current = parent_observation(self.observations)
        if previous is None and name not in self.replaced_hosts:
            previous = parent_observation(self.previous_observations)
        if current is not None and current.state in {"failed", "absent"}:
            if previous is None or current.state == "absent":
                return deepcopy(current)
            retained = deepcopy(previous)
            retained.state, retained.complete = "partial", False
            retained.attempted_at = current.attempted_at
            retained.issues = list(dict.fromkeys([*retained.issues, *current.issues,
                "previous observation retained; current acquisition failed"]))
            return retained
        if previous and (current is None or not current.complete):
            retained = deepcopy(previous)
            if current is not None:
                current = deepcopy(current)
                current.value = supplement(current.value, retained.value, [],
                    current_origins=current.origins, other_origins=retained.origins,
                    policy=self.declaration.normalization["reconciliation"])
                return current
            # This is a retained observation, not a new measurement.
            retained.state = "partial"
            retained.complete = False
            retained.issues = [*retained.issues, "previous observation retained; no complete current branch"]
            return retained
        return deepcopy(current) if current is not None else None

    def compose(self, name, fragment):
        """Produce one branch write after every configured source is considered."""
        self.remember(name, fragment)
        value, origins, found, issues, used = {}, {}, False, [], []
        for source in self.policy.source_priority:
            observation = self._source(name, source, fragment.path)
            if observation is None or observation.state in {"failed", "absent", "not_applicable"}:
                continue
            self.observations[(name, source, fragment.path)] = observation
            if not found:
                value, origins = deepcopy(observation.value), deepcopy(observation.origins)
                found = True
            else:
                disagreements = []
                value = supplement(value, observation.value, disagreements,
                                   current_origins=origins, other_origins=observation.origins,
                                   policy=self.declaration.normalization["reconciliation"], scope=fragment.path)
                self.conflicts.extend({"host": name, "branch": fragment.path, "source": source, **item}
                                      for item in disagreements)
                if disagreements:
                    for item in disagreements:
                        logger.debug("TOPOLOGY2 source conflict host=%s branch=%s source=%s path=%s preferred=%s other=%s",
                            name, fragment.path, source, item["path"],
                            safe_detail(item["preferred"]), safe_detail(item["other"]))
                    issues.append("source conflict; preferred value retained")
            used.append(observation)
        if not found:
            return fragment
        from .quality import unresolved_issues, reconcile_record_issues
        selected_sources = set()

        def origin_sources(origin):
            if origin.get("source"):
                selected_sources.add(origin["source"])
            for contributor in origin.get("contributors", []):
                origin_sources(contributor)

        for field, origin in origins.items():
            if field.rsplit(".", 1)[-1] not in self.declaration.normalization["reconciliation"].get("diagnostic_fields", []):
                if field or not isinstance(value, dict) or not value:
                    origin_sources(origin)
        for observation in used:
            if observation.source not in selected_sources:
                continue
            remaining = unresolved_issues(observation.issues, value, self.declaration)
            issues.extend(remaining)
            if not observation.complete and not observation.coverage_only and (remaining or not observation.issues):
                issues.append(f"{observation.source}: branch observation is incomplete")
        reconcile_record_issues(value, self.declaration)
        self.origins[(name, fragment.path)] = origins
        from .quality import missing_fields, resolved_coverage_reason
        missing = missing_fields(fragment.path, value, self.declaration)
        reason = resolved_coverage_reason(fragment.path, "; ".join(dict.fromkeys(issues)),
                                          fragment.missing_fields, missing)
        return replace(fragment, value=value, state="partial" if reason or missing else "ok",
                       reason=reason, missing_fields=missing)

    def registration(self, name, inventory, ports, platform, declaration, attempted_at):
        """Use canonical hardware evidence while preserving an established anchor."""
        from .inventory import chassis, server
        self.declaration = declaration
        # Remote projections may have been acquired before the platform was known.
        # Recheck both current and retained branches against the resolved schema.
        keys = set(self.observations) | set(self.previous_observations)
        for host_name, source, path in keys:
            if host_name == name and path and not declaration.path_applies(path, platform):
                self.not_applicable(name, source, path, attempted_at)
        for path, collector in (("hardware.server", server), ("hardware.chassis", chassis)):
            if not declaration.path_applies(path, platform):
                self.not_applicable(name, self.backbone_source, path, attempted_at)
                continue
            result = collector(inventory, "hardware/system", declaration, platform)
            self.remember(name, Fragment(asset="", path=path, state=result.state, function="registration",
                observed_at=attempted_at, value=result.value, reason=result.reason))
        # Quarantine a lower-priority source if it describes another machine.
        primary = {}
        for source in self.policy.source_priority:
            identity = {}
            for path in self.standard["identity_fields"]:
                branch, field = path.rsplit(".", 1)
                observation = self.observations.get((name, source, branch))
                if observation and field in observation.value:
                    identity[path] = observation.value[field]
            conflict = any(path in primary and not equivalent(primary[path], item, path,
                declaration.normalization["reconciliation"]) for path, item in identity.items())
            if conflict:
                self.failures[f"{source}:{name}:identity"] = "hardware identity contradicts preferred source"
                for path, item in identity.items():
                    if path in primary and not equivalent(primary[path], item, path, declaration.normalization["reconciliation"]):
                        branch, field = path.rsplit(".", 1)
                        self.conflicts.append({"host": name, "branch": branch, "path": field,
                            "source": source, "reason": "hardware identity conflict",
                            "preferred": primary[path], "other": item})
                self.observations = {key: item for key, item in self.observations.items()
                                     if key[:2] != (name, source)}
                self.previous_observations = {key: item for key, item in self.previous_observations.items()
                                             if key[:2] != (name, source)}
                self.lldp.pop((name, source), None)
                self.previous_lldp.pop((name, source), None)
                self.source_aliases.pop((name, source), None)
                self.source_classifications.pop((name, source), None)
                self.classify(name)
                self.aliases[name] = set().union(*(value for key, value in self.source_aliases.items() if key[0] == name))
                self.source_states[(name, source)] = {**self.source_states.get((name, source), {}),
                    "state": "failed", "reason": "hardware identity conflict"}
            else:
                primary.update({path: item for path, item in identity.items() if path not in primary})
        acquired = {key: deepcopy(value) for key, value in self.observations.items() if key[0] == name}
        previous_host = None
        if self.previous:
            matches = [host for host in self.previous.hosts.values() if name == host.name or name in host.aliases]
            if len(matches) != 1 and primary:
                # Renaming a host does not reset its established hardware anchor.
                matches = []
                for host in self.previous.hosts.values():
                    old = to_mapping(host, declaration)
                    shared = [path for path in primary if get_path(old, path)]
                    if shared and all(get_path(old, path) == primary[path] for path in shared):
                        matches.append(host)
            if len(matches) == 1:
                previous_host = matches[0]
                previous_value = to_mapping(previous_host, declaration)
                if any(get_path(previous_value, path) and not equivalent(get_path(previous_value, path), item,
                        path, declaration.normalization["reconciliation"])
                       for path, item in primary.items()):
                    self.replaced_hosts.add(name)
                    self.failures[f"identity:{name}:replacement"] = "current hardware identity differs from previous generation"
                    previous_host = None
        server_fragment = self.compose(name, Fragment(asset="", path="hardware.server", state="absent",
            function="registration", observed_at=attempted_at))
        chassis_fragment = self.compose(name, Fragment(asset="", path="hardware.chassis", state="absent",
            function="registration", observed_at=attempted_at))
        ports = self.compose(name, ports)
        canonical_server, canonical_chassis = server_fragment.value or {}, chassis_fragment.value or {}
        if previous_host is None and self.previous and name not in self.replaced_hosts:
            current_macs = {port.get("mac") for port in (ports.value or {}).values() if port.get("mac")}
            matches = [host for host in self.previous.hosts.values()
                       if host.identity_anchor == "base_mac" and host.identity_mac in current_macs
                       and not any(get_path(to_mapping(host, declaration), path)
                           and get_path(to_mapping(host, declaration), path) != value for path, value in primary.items())]
            if len(matches) == 1:
                previous_host = matches[0]
        # Reuse the current registration algorithm through its canonical inputs.
        # Raw inventory identity is independent of the platform's canonical form.
        # A switch can report a usable UUID without having a Server branch.
        anchor_system = canonical_server if declaration.path_applies("hardware.server", platform) else None
        anchor = asset_of(inventory, ports.value or {}, platform=platform, declaration=declaration,
                          system=anchor_system, chassis=canonical_chassis)
        if previous_host is not None:
            if previous_host.identity_anchor != "base_mac" or not ports.value or any(
                    port.get("mac") == previous_host.identity_mac for port in ports.value.values()):
                anchor = (previous_host.identity_anchor, previous_host.asset)
            else:
                # Name/IP alone cannot transfer a MAC-anchored machine's ID.
                self.replaced_hosts.add(name)
                # Earlier registration projections may contain retained leaves.
                # Recompose solely from this pass before registering a replacement.
                self.observations = {key: value for key, value in self.observations.items() if key[0] != name}
                self.observations.update(acquired)
                self.origins = {key: value for key, value in self.origins.items() if key[0] != name}
                server_fragment = self.compose(name, Fragment(asset="", path="hardware.server", state="absent",
                    function="registration", observed_at=attempted_at))
                chassis_fragment = self.compose(name, Fragment(asset="", path="hardware.chassis", state="absent",
                    function="registration", observed_at=attempted_at))
                ports = self.compose(name, ports)
                canonical_server, canonical_chassis = server_fragment.value or {}, chassis_fragment.value or {}
                anchor_system = canonical_server if declaration.path_applies("hardware.server", platform) else None
                anchor = asset_of(inventory, ports.value or {}, platform=platform, declaration=declaration,
                                  system=anchor_system, chassis=canonical_chassis)
                previous_host = None
        return anchor, ports, previous_host

    def extra_paths(self, name, declared):
        """Expose supplemental writable branches absent from the Checkmk catalogue."""
        return sorted({key[2] for key in (*self.observations, *self.previous_observations)
                       if key[0] == name and key[2] not in declared and key[1] != self.backbone_source})

    def _lldp_source(self, name, source):
        """Retain missing rows and their capture times until a complete refresh."""
        key = (name, source)
        current = self.lldp.get(key)
        previous = self.previous_lldp.get(key) if name not in self.replaced_hosts else None
        if current is None and previous is None:
            return None

        def captures(record, retained=False):
            entries = deepcopy(record.get("captures", [{"row": row,
                "observed_at": record["observed_at"], "state": "ok"}
                for row in record["rows"]]))
            if retained or not record["complete"]:
                for entry in entries:
                    entry["state"] = "partial"
            return entries

        record = deepcopy(current or previous)
        entries = captures(record, retained=current is None)
        if previous is not None and (current is None or not current["complete"]):
            def identity(row):
                return (row.get("local_port"), row.get("local_port_id"), row.get("local_port_id_subtype"),
                        row.get("local_port_number"), row.get("neighbor_id") or row.get("neighbor_name"),
                        row.get("neighbor_port"))
            present = {identity(entry["row"]) for entry in entries}
            entries.extend(entry for entry in captures(previous, retained=True)
                           if identity(entry["row"]) not in present)
            record["complete"] = False
        record["rows"] = [entry["row"] for entry in entries]
        record["captures"] = entries
        self.lldp[key] = record
        return record

    def apply_lldp(self, snapshot, name, asset, inventory, attempted_at, declaration, platform):
        """Reuse host_lldp independently for each source, then reconcile observations."""
        host = snapshot.hosts[asset]
        base = to_mapping(host.network, declaration)
        physical = {key: to_mapping(value, declaration) for key, value in host.hardware.ports.items()}
        interfaces = base.get("interfaces", {})
        values, origins, found, issues = {}, {}, False, []
        for source in self.policy.source_priority:
            if source == self.backbone_source and inode(inventory, "networking/lldp_cache/neighbors") is not None:
                self.lldp[(name, source)] = {
                    "rows": irows(inventory, "networking/lldp_cache/neighbors"),
                    "observed_at": None, "complete": True}
            record = self._lldp_source(name, source)
            if record is None:
                continue
            fragment = host_lldp(None, physical, attempted_at, asset,
                declaration=declaration, platform=platform, interfaces=interfaces, rows=record["rows"])
            state = fragment.state if record["complete"] else "partial"
            if state != "ok":
                issues.append(fragment.reason or f"{source}: incomplete LLDP observation retained")
            if fragment.value is None:
                continue
            projected = {"interfaces": {key: {"lldp_neighbors": row.get("lldp_neighbors", [])}
                                        for key, row in fragment.value.get("interfaces", {}).items()},
                         "lldp_unresolved": fragment.value.get("lldp_unresolved", [])}
            existing = self.observations.get((name, source, "network"))
            source_network = deepcopy(existing.value) if existing else {}
            source_origins = deepcopy(existing.origins) if existing else {}
            source_complete = existing.complete if existing else True
            # Independently acquired network children are still part of this
            # source's own patch. An LLDP overlay must not replace them with
            # an interface-only skeleton when the source snapshot is sealed.
            from .enrichment_projection import put_path
            for (owner, origin, path), item in list(self.observations.items()):
                if owner == name and origin == source and path.startswith("network."):
                    suffix = path.removeprefix("network.")
                    put_path(source_network, suffix, deepcopy(item.value))
                    source_origins.update({f"{suffix}.{field}".rstrip("."): deepcopy(value)
                                           for field, value in item.origins.items()})
                    source_complete = source_complete and item.complete
            for key, row in projected.get("interfaces", {}).items():
                # Copy identity fields only from this source's observations or its own LLDP evidence.
                source_network.setdefault("interfaces", {}).setdefault(key, {"name": key, "addresses": {}}).update(row)
            source_network["lldp_unresolved"] = projected["lldp_unresolved"]
            observed = BranchObservation(source, "network", source_network, record["observed_at"],
                attempted_at, record["complete"], [], state)
            stamp(observed)
            observed.origins.update(source_origins)
            observed.complete = observed.complete and source_complete
            self.observations[(name, source, "network")] = observed
            contributors = []
            for entry in record["captures"]:
                origin = {"source": source, "observed_at": entry["observed_at"],
                          "attempted_at": attempted_at, "state": entry["state"]}
                if origin not in contributors:
                    contributors.append(origin)
            source_origin = {path: {"source": source,
                "observed_at": None if source == self.backbone_source else record["observed_at"],
                "attempted_at": attempted_at, "state": state,
                **({"contributors": deepcopy(contributors)} if contributors else {})}
                for path, _ in leaves(projected)}
            if not found:
                values, origins, found = projected, source_origin, True
            else:
                values = supplement(values, projected, [], current_origins=origins, other_origins=source_origin)
                for item in projected.get("lldp_unresolved", []):
                    if item not in values.setdefault("lldp_unresolved", []):
                        values["lldp_unresolved"].append(item)
        if found:
            # Preserve all non-LLDP network fields. No alternative link algorithm.
            for key, row in values.get("interfaces", {}).items():
                base.setdefault("interfaces", {}).setdefault(key, {}).update(row)
            base["lldp_unresolved"] = values.get("lldp_unresolved", [])
            self.origins.setdefault((name, "network"), {}).update(origins)
            merge(snapshot, Fragment(asset=asset, path="network", state="partial" if issues else "ok",
                  function="host_lldp", reason="; ".join(dict.fromkeys(issues)),
                  observed_at=attempted_at, value=base), declaration, rebuild_indexes=False)
            for key, port in list(host.hardware.ports.items()):
                interface = host.network.interfaces.get(key)
                neighbors = interface.lldp_neighbors if interface else ()
                host.hardware.ports[key] = replace(port, lldp_neighbors=neighbors,
                    lldp_neighbor=neighbors[0] if len(neighbors) == 1 else None)
                origin = origins.get(f"interfaces.{key}.lldp_neighbors")
                if origin is not None:
                    port_origins = self.origins.setdefault((name, "hardware.ports"), {})
                    port_origins[f"{key}.lldp_neighbors"] = deepcopy(origin)
                    if len(neighbors) == 1:
                        port_origins[f"{key}.lldp_neighbor"] = deepcopy(origin)

    def finish(self, snapshot):
        """Stage source observations for publication into source-owned records."""
        from .extensions import retain
        from .records import from_mapping
        from .class_factory import factory_for
        factory = factory_for(self.declaration)
        registered = {host.name for host in snapshot.hosts.values()}
        # Configuration remains useful before hardware identity is available.
        # Reuse the unresolved-target population instead of fabricating a Host
        # from a hostname, configured VIP or DNS answer.
        for name, target in self.selected.items():
            previous = self.previous.monitoring_targets.get(name) if self.previous else None
            if name in registered or not (any(key[0] == name for key in self.extension_captures)
                    or any(owner == name for owner, _ in self.source_states)
                    or previous and any(source in previous.sources for source in self.policy.source_priority)):
                continue
            pending = snapshot.monitoring_targets.get(name)
            if pending is None:
                pending = from_mapping(factory.classes["MonitoringTarget"], {
                    "name": name, "criticality": target.criticality, "platform": target.platform,
                    "reported_checkmk_address": target.address, "object_role": "unresolved_asset"})
                snapshot.monitoring_targets[name] = pending
            for source in self.policy.source_priority:
                current = self.extension_captures.get((name, source))
                old = previous.sources.get(source) if previous else None
                raw = retain(current, to_mapping(old.raw) if old and old.raw else None, self.declaration)
                paths = {path for owner, origin, path in [*self.observations, *self.previous_observations]
                         if owner == name and origin == source}
                observations = [item for path in paths if (item := self._source(name, source, path)) is not None]
                if not raw and not observations and (name, source) not in self.source_states:
                    continue
                patch, coverage = {}, {}
                from .enrichment_projection import put_path
                for item in observations:
                    if item.state in {"ok", "partial"} and item.value and not item.coverage_only:
                        if item.path:
                            put_path(patch, item.path, item.value)
                        else:
                            patch.update(item.value)
                    coverage[item.path or "$host"] = {"observed_at": item.observed_at,
                        "attempted_at": item.attempted_at, "complete": item.complete,
                        "state": item.state, "issues": item.issues, "origins": item.origins}
                evidence = {"patch": patch, "coverage": coverage,
                    "metadata": self.source_states.get((name, source), to_mapping(old.metadata) if old else {})}
                if raw:
                    evidence["raw"] = raw
                pending.sources[source] = from_mapping(factory.classes["SourceEvidence"], evidence)
            for branch in ("network", "services"):
                selected = self.compose(name, Fragment(asset="", path=branch, state="absent",
                    function="unresolved_configuration", observed_at=now()))
                if selected.value is not None:
                    setattr(pending, branch, factory.branch(branch, selected.value))
        for asset, host in snapshot.hosts.items():
            previous = self.previous.hosts.get(asset) if self.previous and host.name not in self.replaced_hosts else None
            for source in self.policy.source_priority:
                if source == self.backbone_source:
                    continue
                if self.source_states.get((host.name, source), {}).get("reason") == "hardware identity conflict":
                    # Retain this rejected source's safe current capture for
                    # auditing, while its normalized patch stays quarantined.
                    current = self.extension_captures.get((host.name, source))
                    if current:
                        host.extensions[source] = from_mapping(type(host)._FACTORY.classes["ExtensionSource"], current)
                    continue
                current = self.extension_captures.get((host.name, source))
                old = to_mapping(previous.extensions.get(source), self.declaration) if previous and source in previous.extensions else None
                result = retain(current, old, self.declaration)
                if result:
                    host.extensions[source] = from_mapping(type(host)._FACTORY.classes["ExtensionSource"], result)
        snapshot.inventory_observations = deepcopy(self.observations)
        snapshot.inventory_lldp = deepcopy(self.lldp)
        from .merge import read_path
        for (name, branch), origins in self.origins.items():
            host = next((host for host in snapshot.hosts.values() if host.name == name), None)
            if host is not None:
                existing = {path for path, _ in leaves(to_mapping(read_path(snapshot, host.asset, branch), self.declaration))}
                snapshot.inventory_origins[(name, branch)] = {
                    path: deepcopy(origin) for path, origin in origins.items() if path in existing}
        import json
        unique = {json.dumps(item, sort_keys=True): item for item in self.conflicts}
        snapshot.inventory_report = {"conflicts": list(unique.values()),
            "sources": [{"host": name, "source": source, **status}
                        for (name, source), status in sorted(self.source_states.items())]}
        snapshot.source_failures.update(self.failures)
        for asset, host in snapshot.hosts.items():
            target = self.selected.get(host.name)
            if target:
                snapshot.connection_targets[asset] = {"inventory_host": target.inventory_name,
                    "address": target.address, "monitored": target.monitored}


class GraphEnricher:
    """Prepare validated inventory and acquire observations at startup/refresh."""

    def __init__(self, settings, declaration):
        """Read source standard once; do no network work in container construction."""
        self.settings, self.declaration = settings, declaration
        self.standard = load_standard(settings.enrichment.standard_file, declaration)
        platforms = declaration.kinds["Host"]["fields"]["platform"]["values"]
        if any(platform not in platforms for platform in settings.inventory_platforms.values()):
            raise ValueError("inventory_platforms contains an undeclared platform")
        from .collector_registry import CollectorRegistry
        self.registry = CollectorRegistry(self.standard)
        self.policy = self.registry.configure(settings)

    async def collect_static(self, reader):
        """Acquire static source data from YAML-selected adapters."""
        from .sources import RawData
        result = RawData(required_queries=())
        for source, spec, adapter in self.registry.phase("static", self.settings):
            acquired = await adapter.acquire(reader, self.settings, self.standard)
            result.hosts.update(acquired.hosts)
            result.inventory.update(acquired.inventory)
            result.services.update(acquired.services)
            result.failures.update(acquired.failures)
            result.source_queries.update(acquired.source_queries)
            result.required_queries = tuple(dict.fromkeys((*result.required_queries, *acquired.required_queries)))
        return result

    async def collect_domains(self, snapshot, previous=None, *, sources=None):
        """Stage registered native domains before the generation's single reindex.

        A domain has its own native records and does not require a fabricated
        Host or connection-inventory target. Failed acquisition keeps the last
        published values and their observation times on a private replacement.
        """
        from .class_factory import factory_for
        from .records import from_mapping

        factory = factory_for(self.declaration)
        for source, spec, adapter in self.registry.phase("domain", self.settings, sources=sources):
            snapshot.source_failures.pop(source, None)
            root = spec["root"]
            kind = self.declaration.kinds["Snapshot"]["fields"][root]["type"]
            acquisition_field = self.declaration.kinds[kind]["acquisition_field"]
            attempted_at = now()
            try:
                payload = await adapter.acquire(snapshot, self.settings, self.standard, previous=previous)
                violations = self.declaration.check_record(kind, payload)
                if violations:
                    raise ValueError("domain collector returned an invalid canonical record")
                domain = from_mapping(factory.classes[kind], payload)
            except Exception as exc:
                reason = getattr(exc, "safe_reason", type(exc).__name__)
                old = getattr(previous, root, None) if previous is not None else None
                payload = deepcopy(to_mapping(old, self.declaration)) if old is not None else {}
                metadata = dict(payload.get(acquisition_field) or {})
                metadata.update(state="failed", attempted_at=attempted_at, reason=reason, adapter=spec["adapter"])
                payload[acquisition_field] = metadata
                domain = from_mapping(factory.classes[kind], payload)
                logger.warning("TOPOLOGY2 domain acquisition failed source=%s error_type=%s", source, type(exc).__name__)
            setattr(snapshot, root, domain)
            acquisition = getattr(domain, acquisition_field)
            if acquisition.state in {"failed", "partial"}:
                snapshot.source_failures[source] = acquisition.reason or acquisition.state

    async def acquire(self, raw, previous=None, *, generation=None):
        """Form targets first, then collect independent sources with bounded concurrency."""
        settings, policy = self.settings, self.policy
        if not any(True for _ in self.registry.phase("remote", settings)):
            return EnrichmentPass(self.standard, policy, previous=previous, declaration=self.declaration)
        try:
            resolved = await asyncio.to_thread(resolve_inventory, settings)
        except Exception as exc:
            raise RuntimeError("graph inventory baseline resolution failed") from exc
        plan = connections.candidates(raw, resolved, settings, self.standard,
                                     generation or f"topology2-{uuid4().hex}")
        if previous:
            for target in plan.targets:
                matches = [host for host in previous.hosts.values()
                           if target.name == host.name or target.name in host.aliases]
                if target.platform == "unknown" and len(matches) == 1:
                    target.platform = matches[0].platform
        await connections.probe_targets(plan, settings, self.standard)
        result = EnrichmentPass(self.standard, policy, plan, previous, declaration=self.declaration)
        result.failures.update(plan.failures)
        try:
            content = connections.render(plan, settings, self.standard)
            plan.inventory_path = await asyncio.to_thread(connections.stage_validated, content, settings)
        except Exception as exc:
            logger.warning("TOPOLOGY2 inventory validation failed error_type=%s", type(exc).__name__)
            raise RuntimeError("graph connection inventory validation failed") from exc
        collector_settings = settings.model_copy(update={"runtime_inventory_path": plan.inventory_path})
        logger.info("TOPOLOGY2 inventory prepared targets=%s unclassified=%s generation=%s",
                    len(plan.targets), sum(target.method == "unclassified" for target in plan.targets), plan.generation)
        semaphore = asyncio.Semaphore(policy.concurrency)

        async def run(source, spec, adapter, selected):
            """Isolate source/host failure through one transport-neutral executor."""
            if not selected:
                return
            try:
                async with semaphore:
                    async with asyncio.timeout(getattr(settings, spec["timeout_setting"]) if spec.get("timeout_setting") else policy.host_timeout_seconds):
                        answer = await adapter.acquire(selected if adapter.batch else selected[0], collector_settings, self.standard)
                if adapter.batch:
                    for target in selected:
                        if target.name not in answer:
                            reason = getattr(answer, "failures", {}).get(target.name, "facts not returned")
                            result.source_states[(target.name, source)] = {"state": "failed", "attempted_at": now(), "reason": reason}
                            result.failures[f"{source}:{target.name}"] = reason
                            logger.warning("TOPOLOGY2 enrichment failed source=%s hosts=%s reason=%s", source, target.name, reason)
                            continue
                        payload, captured, complete = answer[target.name]
                        result.add(target.name, source, payload, self.declaration, captured, complete=complete)
                else:
                    payload, complete, issues = answer
                    target = selected[0]
                    result.add(target.name, source, payload, self.declaration, now(), complete=complete)
                    if issues:
                        result.failures[f"{source}:{target.name}"] = "; ".join(issues)
            except Exception as exc:
                for target in selected:
                    reason = getattr(exc, "safe_reason", type(exc).__name__)
                    result.failures[f"{source}:{target.name}"] = reason
                    result.source_states[(target.name, source)] = {"state": "failed", "attempted_at": now(), "reason": reason,
                        "adapter": spec["adapter"]}
                    branches = set()
                    for path, projection in spec.get("projections", {}).items():
                        branch = ("network" if path.startswith("network.") else
                                  "hardware.server" if path.startswith("hardware.server.") else path)
                        branches.add(path if projection.get("scope") == "branch" else branch)
                        if projection.get("kind") == "Interface":
                            branches.add("hardware.ports")
                    for branch in branches:
                        key = (target.name, source, branch)
                        result.observations[key] = BranchObservation(
                            source, branch, {}, None, now(), False, [reason], "failed", {}, True)
                logger.warning("TOPOLOGY2 enrichment failed source=%s hosts=%s error_type=%s reason=%s detail=%s", source,
                               ",".join(t.name for t in selected), type(exc).__name__, getattr(exc, "safe_reason", type(exc).__name__),
                               safe_detail(getattr(exc, "safe_detail", str(exc))))

        calls = []
        for source, spec, adapter in self.registry.phase("remote", settings):
            selected = [target for target in plan.targets if self.registry.selected(source, target)]
            if adapter.batch:
                calls.append(run(source, spec, adapter, selected))
            else:
                calls.extend(run(source, spec, adapter, [target]) for target in selected)
        try:
            await asyncio.gather(*calls)
        except BaseException:
            connections.discard_staged(plan.inventory_path)
            raise
        return result

    async def publish_inventory(self, enrichment, generation):
        """Keep the operator inventory marker aligned with the staged graph generation."""
        if enrichment.plan is None:
            return
        enrichment.plan.generation = generation
        for target in enrichment.plan.targets:
            platform, _ = enrichment.classifications.get(target.name, (target.platform, "unknown"))
            if platform != "unknown":
                target.platform = platform
                connections.classify_target(target, self.standard)
        content = connections.render(enrichment.plan, self.settings, self.standard)
        staged = await asyncio.to_thread(connections.stage_validated, content, self.settings)
        previous_path, enrichment.plan.inventory_path = enrichment.plan.inventory_path, staged
        connections.discard_staged(previous_path)

    async def rollback_inventory(self, enrichment):
        """Discard an unpublished generation without touching the active inventory."""
        if enrichment is not None and enrichment.plan is not None:
            connections.discard_staged(enrichment.plan.inventory_path)
