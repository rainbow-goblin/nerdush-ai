"""Bind explicit request identities and declared measurements to selected evidence.

This is a library contract, not another model/planner call. Only exact published
identities and catalogue aliases establish requirements; uncertain prose remains
the model's responsibility. Follow-ups reuse the previous measurement contract,
never its potentially incomplete preview or its presentation labels.
"""
from __future__ import annotations

import re
from functools import lru_cache

from nerdush.presentation.records import projected_semantics, record_view
from nerdush.semantic_catalog import SemanticFieldCatalog, normalize_semantic_name


@lru_cache(maxsize=1)
def metric_catalog():
    """Load the shared semantic catalogue once for query and answer validation."""
    return SemanticFieldCatalog.load_default()


def metric_definitions():
    """Expose declared performance bindings without creating a second catalogue."""
    return {key: definition for key, definition in metric_catalog().document.fields.items()
            if definition.performance is not None}


def mentions(text, alias):
    """Match complete identifiers/phrases, preserving Unicode and punctuation."""
    words = re.split(r"[\s_]+", alias.strip())
    return bool(words and re.search(r"(?<![\w.-])" + r"[\s_]+".join(map(re.escape, words))
                                   + r"(?![\w-]|\.\w)", text, re.IGNORECASE))


def infer_requirements(text, repository, previous=None):
    """Resolve exact named targets and metric families, with conservative follow-ups."""
    previous = previous or {}
    definitions = metric_definitions()
    # Reuse the field catalogue for explicit inventory field requests too.
    # Broad words such as CPU, memory, storage and model do not alone select a
    # precise quantity; their meaning still belongs to request understanding.
    generic = {"cpu", "memory", "ram", "storage", "model", "status", "state", "platform", "address", "ip", "vendor"}
    requested_fields = [key for key, definition in metric_catalog().document.fields.items()
                        if definition.performance is None and any(
                            normalize_semantic_name(alias) not in generic and mentions(text, alias)
                            for alias in definition.aliases)]
    families = {definition.performance.family for definition in definitions.values()
                if any(mentions(text, alias) for alias in definition.performance.family_aliases)}
    named_metrics = {key for key, definition in definitions.items()
                     if mentions(text, definition.performance.metric) or mentions(text, key)}
    explicit_metrics = named_metrics | {key for key, definition in definitions.items()
                        if any(re.search(pattern, text, re.IGNORECASE)
                               for pattern in definition.performance.request_patterns)}
    if not families and named_metrics:
        families = {definitions[key].performance.family for key in named_metrics}
    if not families and previous.get("metrics") and any(re.search(pattern, text, re.IGNORECASE)
            for pattern in metric_catalog().document.request_context.followup_patterns):
        families = {definitions[key].performance.family for key in previous["metrics"] if key in definitions}
    metrics = [key for key, definition in definitions.items() if definition.performance.family in families
               and (not explicit_metrics or key in explicit_metrics)]
    targets, ambiguous, target_assets = [], [], {}
    if repository is not None and repository.ready:
        snapshot = repository.capture().snapshot
        candidates = {name: [name] for name in snapshot.monitoring_targets}
        references = snapshot.by_reference if snapshot.indexes is not None else {
            alias: {asset} for asset, host in snapshot.hosts.items() for alias in [host.name, *host.aliases]}
        named = {asset for alias, assets in references.items() if mentions(text, alias) for asset in assets}
        for alias, assets in references.items():
            # Plain words can name software or a domain. Require a locator-like
            # token, an explicit host marker or quoting before treating one as ID.
            explicit = bool(len(named) > 1 or re.search(r"[\d./:@-]", alias) or re.search(
                r"(?:\bhosts?\b|\bservers?\b|\bхост\w*\b|\bfor\b|\bof\b|\bon\b|\bonly\b|\bwho\s+is\b|\bfind\b|\bresolve\b|для|\bу|[\"'`])\s*" + re.escape(alias) + r"(?![\w-]|\.\w)", text, re.I)
                or re.search(re.escape(alias) + r"[’']s\b", text, re.I))
            if explicit and mentions(text, alias):
                candidates[alias] = [snapshot.hosts[asset].name for asset in assets if asset in snapshot.hosts]
                for asset in assets:
                    if asset in snapshot.hosts:
                        target_assets[snapshot.hosts[asset].name] = asset
        for alias, names in candidates.items():
            if not mentions(text, alias):
                continue
            if len(names) == 1:
                targets.extend(names)
            elif names:
                ambiguous.append(alias)
    if metrics and not targets and not any(re.search(pattern, text, re.I)
            for pattern in metric_catalog().document.request_context.fleet_patterns):
        if set(metrics) & set(previous.get("metrics", [])):
            targets = previous.get("targets", [])
    fleet = any(re.search(pattern, text, re.I) for pattern in metric_catalog().document.request_context.fleet_patterns)
    canonical = bool(re.search(r"\bcanonical\b|каноническ|\bmissing\b.*\b(?:required|mandatory)\b.*\binventory\b|отсутств.*обязательн.*инвентар", text, re.I))
    provenance = canonical and bool(re.search(r"\bsource\b|provenance|источник|происхожд", text, re.I))
    return {"targets": sorted(set(targets)), "metrics": metrics, "ambiguous_targets": ambiguous,
            "requested_fields": requested_fields,
            "exact_targets": bool(targets and re.search(r"\bonly\b|только", text, re.I)),
            "target_assets": {name: target_assets[name] for name in targets if name in target_assets},
            "canonical_view": canonical, "field_provenance": provenance,
            "requires_records": bool(targets or fleet)}


def previous_requirements(graph, scope):
    """Use only the preceding final selection, not arbitrary discovery intermediates."""
    inherited = graph.inherited_results.get(scope, {})
    contracts = [inherited[ref].get("request_contract", {})
                 for ref in graph.inherited_primary.get(scope, []) if ref in inherited]
    return {key: list(dict.fromkeys(value for contract in contracts for value in contract.get(key, [])))
            for key in ("targets", "metrics")}


def requirement_errors(requirements, selections, presentation):
    """Require numeric, provenance-backed coverage for each requested measurement."""
    structural_errors = []
    observed_targets = {host for result in selections.values() for host in result.get("target_coverage", [])}
    if requirements.get("exact_targets"):
        structural_errors.extend("unexpected_target:" + host for host in sorted(observed_targets-set(requirements["targets"])))
    targets_present = set(requirements.get("targets", [])).issubset(observed_targets)
    for field in requirements.get("requested_fields", []) if targets_present else ():
        definition = metric_catalog().document.fields[field]
        accepted = {normalize_semantic_name(name) for name in [*definition.aliases, *definition.coverage.accepted_keys]}
        keys = {normalize_semantic_name(name) for result in selections.values()
                for key, spec in {**result.get("column_semantics", {}), **projected_semantics(result)}.items()
                for name in (key, spec.get("field", ""))}
        keys.update(normalize_semantic_name(key) for result in selections.values() for key in result.get("columns", []))
        if not keys.intersection(accepted) and not any(
                normalize_semantic_name(key) in accepted for result in selections.values()
                for row in record_view(result.get("rows", []), result.get("column_semantics", {}))[0] for key in row):
            structural_errors.append("missing_requested_field:" + field)
    if requirements.get("target_assets"):
        owners = {kind for result in selections.values() for spec in projected_semantics(result).values()
                  for kind in [*spec.get("owner_kinds", []), spec.get("kind", "")]}
        if "MonitoringTarget" in owners and not owners.intersection({"Host", "SemanticHost"}):
            structural_errors.append("resolved_host_requires_host_selection")
    if requirements.get("canonical_view"):
        owners = {kind for result in selections.values() for item in projected_semantics(result).values()
                  for kind in item.get("owner_kinds", [])}
        if "MonitoringTarget" in owners and "Host" not in owners:
            structural_errors.append("canonical_inventory_requires_hosts")
        if any(item.get("source_scope") in {"source_patch", "mixed"}
               for result in selections.values() for item in projected_semantics(result).values()):
            structural_errors.append("canonical_view_contains_source_patch")
        if requirements.get("field_provenance") and not any(
                item.get("kind") == "SourceOrigin" and item.get("field") == "key"
                for result in selections.values() for item in projected_semantics(result).values()):
            structural_errors.append("provenance_requires_field_locator")
    if not requirements.get("metrics"):
        if not selections or not requirements.get("targets"):
            return structural_errors
        observed = {host for result in selections.values() for host in result.get("target_coverage", [])}
        return structural_errors + ["missing_requested_target:" + host for host in requirements.get("targets", []) if host not in observed]
    definitions = metric_definitions()
    covered, targets = set(), set()
    for ref, result in selections.items():
        rows, _ = record_view(result.get("rows", []), result.get("column_semantics", {}))
        metadata = projected_semantics(result)
        columns = presentation.result_columns.get(ref, presentation.columns)
        shown = {column.key for column in columns} if columns else set(result.get("columns", []))
        # Sole record views expose their numeric fields through the same schema.
        if len(shown) == 1 and rows and not shown & set(rows[0]):
            shown = set(rows[0])
        for row in rows:
            host = row.get("host", row.get("host_name", row.get("name")))
            if host is None:
                continue
            targets.add(str(host))
            for column in shown:
                measurement = metadata.get(column, {}).get("measurement", {})
                metric = measurement.get("metric")
                if not metric or not measurement.get("source_backed"):
                    continue
                value = row.get(column)
                if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))
                        and not (isinstance(value, dict) and set(value) == {"decimal"})):
                    continue
                for key in requirements["metrics"]:
                    if key in definitions and definitions[key].performance.metric == metric:
                        binding = definitions[key].performance
                        # infra.perf returns the raw number; a declaration with
                        # scaling must use the catalogue metric procedure.
                        if "source_unit" in measurement and binding.source_units.get(measurement["source_unit"] or "") != 1:
                            continue
                        # Explicit missing metrics are valid evidence only when a
                        # complete acquisition produced a runtime gap for them.
                        if value is not None or result.get("metric_coverage", {}).get(str(host), {}).get(metric):
                            covered.add((str(host), key))
    wanted = requirements.get("targets") or sorted(targets)
    if not wanted:
        return structural_errors + (["requested_measurements_require_target_records"] if requirements.get("requires_records") else [])
    errors = structural_errors + ["missing_requested_target:" + host for host in wanted if host not in targets]
    errors.extend("missing_requested_measurement:" + host + ":" + key
                  for host in wanted for key in requirements["metrics"] if (host, key) not in covered)
    return errors
