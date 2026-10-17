"""Declarative links from static component identities to request-time observations."""

from __future__ import annotations

import keyword
import logging
import math
import re
from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import TYPE_CHECKING, Any

from .metrics import LiveSource, SensorReading
from .class_factory import factory_for
from .records import ComponentReport
from .normalization import normalize

if TYPE_CHECKING:
    from .catalogue import Catalogue
    from .model import Snapshot

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ComponentBinding:
    name: str
    services: tuple[Any, ...]
    issues: tuple[str, ...] = ()
    host: str = ""
    path: str = ""
    key: str | None = None


def validate_components(document: dict, declaration, scalar_types: dict) -> tuple[dict, dict]:
    """Validate data-only component selectors and generated observation shapes."""
    if not isinstance(document, dict):
        raise ValueError("components must be a mapping")  # noqa: TRY004 - invalid configuration value
    classes, owners = {}, set()
    for name, spec in document.items():
        if not isinstance(spec, dict) or set(spec) - {"record", "commands", "item", "targets", "fields"}:
            raise ValueError(f"{name}: invalid component declaration")
        shape = declaration.kinds.get(spec.get("record"), {}).get("fields", {})
        if not shape or set(shape) != set(spec.get("fields", {})) | {"sources", "issues"}:
            raise ValueError(f"{name}: component fields must match schema.yml")
        commands = spec.get("commands")
        if not isinstance(commands, list) or not commands or any(not isinstance(c, str) or not c for c in commands):
            raise ValueError(f"{name}: invalid source commands")
        pattern = re.compile(spec.get("item", r"^(?P<item>.+)$"))
        if "item" not in pattern.groupindex:
            raise ValueError(f"{name}: item pattern must name its item group")
        targets = spec.get("targets")
        if not isinstance(targets, list) or not targets:
            raise ValueError(f"{name}: missing component targets")
        for target in targets:
            if not isinstance(target, dict) or set(target) - {"path", "kind", "keyed", "create", "identity", "aliases", "identity_profile"}:
                raise ValueError(f"{name}: invalid component target")
            kind = target.get("kind")
            static = declaration.kinds.get(kind, {}).get("fields", {})
            if not static or kind in owners or not re.fullmatch(r"[a-z][a-z_]*(?:\.[a-z][a-z_]*)+", target.get("path", "")):
                raise ValueError(f"{name}: invalid or duplicate component owner")
            owners.add(kind)
            if type(target.get("keyed")) is not bool or type(target.get("create")) is not bool:
                raise ValueError(f"{name}: invalid component projection policy")
            if set(target.get("identity", {})) - set(static) or set(target.get("aliases", [])) - set(static):
                raise ValueError(f"{name}: undeclared component identity")
            if any(not isinstance(v, str) for v in target.get("identity", {}).values()):
                raise ValueError(f"{name}: component identity must contain text")
            profile = target.get("identity_profile")
            if profile is not None:
                if not isinstance(profile, str) or not profile:
                    raise ValueError(f"{name}: invalid component identity profile")
                rule = declaration.normalization.get("profiles", {}).get(profile, {})
                if kind not in rule.get("kinds", []) or not rule.get("key"):
                    raise ValueError(f"{name}: invalid component identity profile")
            current = "Host"
            for segment in target["path"].split("."):
                rule = declaration.kinds.get(current, {}).get("fields", {}).get(segment)
                if rule is None:
                    raise ValueError(f"{name}: undeclared component path")
                inner = re.fullmatch(r"map\[str -> ([A-Za-z_0-9]+)\]", rule["type"])
                current = inner[1] if inner else rule["type"]
            if current != kind or rule["type"].startswith("map[") != target["keyed"]:
                raise ValueError(f"{name}: component target does not match its schema")
            if set(spec["fields"]).intersection(static):
                raise ValueError(f"{name}: component live properties conflict with static fields")
        for prop, rule in spec["fields"].items():
            if not isinstance(rule, dict) or set(rule) - {"metric", "column", "commands", "units", "multiplier", "parser"}:
                raise ValueError(f"{name}.{prop}: invalid metric projection")
            if "parser" in rule:
                parser = rule["parser"]
                if (shape[prop]["type"] != "list[SensorReading]" or set(rule) != {"parser"}
                        or not isinstance(parser, dict) or set(parser) != {"column", "split", "pattern", "ignore"}
                        or parser["column"] not in declaration.kinds["ServiceLive"]["fields"]):
                    raise ValueError(f"{name}.{prop}: invalid sensor parser")
                for pattern in (parser["split"], parser["pattern"], parser["ignore"]):
                    re.compile(pattern)
                if set(re.compile(parser["pattern"]).groupindex) != {"name", "status"}:
                    raise ValueError(f"{name}.{prop}: sensor parser must name its identity/status groups")
                continue
            if (shape[prop]["type"] not in {"int", "float", "text", "str"}
                    or prop.startswith("_") or not prop.isidentifier() or keyword.iskeyword(prop)):
                raise ValueError(f"{name}.{prop}: invalid component field")
            if ("metric" in rule) == ("column" in rule):
                raise ValueError(f"{name}.{prop}: select a metric or a source column")
            if "column" in rule and rule["column"] not in declaration.kinds["ServiceLive"]["fields"]:
                raise ValueError(f"{name}.{prop}: column must be declared in ServiceLive")
            if set(rule.get("commands", commands)) - set(commands):
                raise ValueError(f"{name}.{prop}: undeclared source command")
            if not isinstance(rule.get("units", [""]), list) or any(not isinstance(u, str) for u in rule.get("units", [""])):
                raise ValueError(f"{name}.{prop}: units must be a list")
            multiplier = Decimal(str(rule.get("multiplier", 1)))
            if not multiplier.is_finite() or multiplier <= 0:
                raise ValueError(f"{name}.{prop}: invalid unit multiplier")
        classes[name] = factory_for(declaration).classes[spec["record"]]
    return document, classes


def _selected(host, spec: dict, *, component: str = "", report: ComponentReport | None = None) -> list[tuple[str, Any]]:
    pattern = re.compile(spec.get("item", r"^(?P<item>.+)$"))
    result = []
    # Unresolved targets can retain configured services too; component Live
    # bindings must continue to use their independent monitoring checks.
    services = host.checks if hasattr(host, "checks") else host.services
    for service in services.values():
        command = (service.check_command or "").split("!", 1)[0]
        if command not in spec["commands"]:
            continue
        coverage = report.coverage.setdefault(component, type(report)._FACTORY.classes["SelectorCoverage"]()) if report is not None else None
        if coverage is not None:
            coverage.selected += 1
        match = pattern.fullmatch(service.checkmk_description or "")
        if match and match["item"]:
            result.append((match["item"], service))
            if coverage is not None:
                coverage.matched += 1
        else:
            if coverage is not None:
                coverage.unmatched += 1
                report.gaps.append(type(report)._FACTORY.classes["SelectorGap"](
                    host=host.name, component=component, service=service.checkmk_description,
                    command=command, item_pattern=pattern.pattern))
            logger.warning("TOPOLOGY2 component binding unmatched host=%s service=%s command=%s item_pattern=%s",
                           host.name, service.checkmk_description, command, pattern.pattern)
    return result


def _parent(host, path: str) -> tuple[Any, str]:
    segments = path.split(".")
    parent = host
    for segment in segments[:-1]:
        parent = getattr(parent, segment)
    return parent, segments[-1]


def _identity(item: str, target: dict, catalogue: Catalogue):
    """Use the same declared identity normalization for creation and binding."""
    values = {key: item if value == "$item" else value
              for key, value in target.get("identity", {}).items() if value != "$services"}
    if not target.get("identity_profile"):
        return item, values
    result = normalize(values, target["kind"], catalogue.declaration,
                       source=target["identity_profile"])
    if result.key is None:
        logger.warning("TOPOLOGY2 component identity rejected item=%s issues=%s", item, result.issues)
        return None, {}
    return result.key, result.value


def project_components(snapshot: Snapshot, catalogue: Catalogue) -> ComponentReport:
    """Create only identities witnessed in static service descriptors; never query metrics."""
    from . import records

    classes = factory_for(catalogue.declaration).classes
    report = classes["ComponentReport"](coverage={name: classes["SelectorCoverage"]() for name in catalogue.components})
    for host in (*snapshot.hosts.values(), *snapshot.monitoring_targets.values()):
        for name, spec in catalogue.components.items():
            selected = _selected(host, spec, component=name, report=report)
            for target in spec["targets"]:
                if not target["create"] or not selected:
                    continue
                parent, attribute = _parent(host, target["path"])
                collection = getattr(parent, attribute)
                for raw_item, _ in selected:
                    item, normalized_identity = _identity(raw_item, target, catalogue)
                    if item is None:
                        continue
                    if target["keyed"] and item in collection:
                        continue
                    values = {k: item if v == "$item" else
                              sorted({s.checkmk_description for _, s in selected}) if v == "$services" else v
                              for k, v in target.get("identity", {}).items()}
                    values.update(normalized_identity)
                    existing = collection if not target["keyed"] else None
                    if existing is not None:
                        # Inventory fields and monitoring descriptors share one
                        # record; creating hardware evidence must not erase its binding.
                        current = records.to_mapping(existing, catalogue.declaration)
                        values = {**values, **current}
                    violations = catalogue.declaration.check_record(target["kind"], values)
                    if violations:
                        raise ValueError(f"invalid component identity {target['path']}: {violations}")
                    record = records.from_mapping(factory_for(catalogue.declaration).classes[target["kind"]], values)
                    if target["keyed"]:
                        collection[item] = record
                    else:
                        setattr(parent, attribute, record)
                        collection = record
                    report.created += int(existing is None)
    logger.info("TOPOLOGY2 component identities projected created=%s selected=%s matched=%s unmatched=%s",
                report.created, sum(c.selected for c in report.coverage.values()),
                sum(c.matched for c in report.coverage.values()), len(report.gaps))
    for name, coverage in report.coverage.items():
        logger.info("TOPOLOGY2 component coverage component=%s selected=%s matched=%s unmatched=%s",
                    name, coverage.selected, coverage.matched, coverage.unmatched)
    return report


def bind_components(snapshot: Snapshot, catalogue: Catalogue) -> dict[int, ComponentBinding]:
    """Keep parent/source links in the request, outside the serializable graph."""
    index = {}
    for host in (*snapshot.hosts.values(), *snapshot.monitoring_targets.values()):
        for name, spec in catalogue.components.items():
            selected = _selected(host, spec)
            for target in spec["targets"]:
                parent, attribute = _parent(host, target["path"])
                value = getattr(parent, attribute)
                objects = value.items() if target["keyed"] else [(None, value)]
                target_selected = [(_identity(item, target, catalogue)[0], service) for item, service in selected]
                target_selected = [(item, service) for item, service in target_selected if item is not None]
                proposed = []
                matches: dict[int, set[int]] = {}
                for key, owner in objects:
                    if owner is None:
                        continue
                    aliases = {str(key)} if key is not None else set()
                    aliases.update(str(getattr(owner, a)) for a in target.get("aliases", []) if getattr(owner, a) is not None)
                    # A decimal SNMP index may be zero padded in Checkmk's item.
                    aliases.update(a.lstrip("0") or "0" for a in tuple(aliases) if a.isdecimal())
                    sources = tuple(service for item, service in target_selected if key is None or item in aliases
                                    or item.isdecimal() and (item.lstrip("0") or "0") in aliases)
                    proposed.append((key, owner, sources))
                    for service in sources:
                        matches.setdefault(id(service), set()).add(id(owner))
                for key, owner, sources in proposed:
                    if id(owner) in index:
                        raise ValueError("a component object is shared between different graph owners")
                    ambiguous = tuple(s for s in sources if len(matches[id(s)]) > 1)
                    issues = tuple(f"ambiguous component identity for service {s.checkmk_description}" for s in ambiguous)
                    sources = tuple(s for s in sources if len(matches[id(s)]) == 1)
                    index[id(owner)] = ComponentBinding(name, sources, issues, host.name, target["path"], key)
                    if issues:
                        logger.warning("TOPOLOGY2 component binding ambiguous host=%s path=%s key=%s reasons=%s",
                                       host.name, target["path"], key, issues)
                    logger.debug("TOPOLOGY2 component bound host=%s path=%s key=%s sources=%s",
                                 host.name, target["path"], key, [s.checkmk_description for s in sources])
    return index


def observe_component(catalogue: Catalogue, name: str, sources: tuple[LiveSource, ...],
                      binding_issues: tuple[str, ...] = ()) -> Any:
    """Project unambiguous values and keep every source and quality diagnostic."""
    spec, values, issues = catalogue.components[name], {}, list(binding_issues)
    shape = catalogue.declaration.kinds[spec["record"]]["fields"]
    metric_sets = {id(source): source.observation.metrics for source in sources}
    if not sources:
        issues.append("no matching live source")
    for prop, rule in spec["fields"].items():
        if "parser" in rule:
            parser, readings = rule["parser"], []
            for source in sources:
                for line in re.split(parser["split"], getattr(source.observation, parser["column"])):
                    if not line.strip() or re.fullmatch(parser["ignore"], line):
                        continue
                    match = re.fullmatch(parser["pattern"], line)
                    if match:
                        readings.append(SensorReading(name=match["name"], status=match["status"],
                                                      text=line, source_service=source.description))
                    else:
                        issues.append(f"{prop}: unrecognized sensor line in {source.description}: {line}")
            values[prop] = tuple(readings)
            continue
        candidates = []
        for source in sources:
            if source.check_command.split("!", 1)[0] not in rule.get("commands", spec["commands"]):
                continue
            if "column" in rule:
                candidates.append(getattr(source.observation, rule["column"]))
                continue
            metrics = metric_sets[id(source)]
            if rule["metric"] not in metrics:
                continue
            try:
                metric = metrics[rule["metric"]]
            except ValueError:
                issues.append(f"{prop}: duplicate source metric")
                continue
            if metric.value is None:
                issues.append(f"{prop}: source reports no numeric value")
                continue
            if metric.unit not in rule.get("units", [""]):
                issues.append(f"{prop}: unexpected input unit {metric.unit!r}")
                continue
            multiplier = Decimal(str(rule.get("multiplier", 1)))
            with localcontext() as precision:
                precision.prec = max(28, len(metric.value.as_tuple().digits) + len(multiplier.as_tuple().digits))
                value = metric.value * multiplier
            scalar = shape[prop]["type"]
            if scalar == "int":
                if value != value.to_integral_value():
                    issues.append(f"{prop}: non-integral value for integer field")
                    continue
                value = int(value)
            elif scalar == "float":
                value = float(value)
                if not math.isfinite(value):
                    issues.append(f"{prop}: value cannot be represented as a finite float")
                    continue
            candidates.append(value)
        if len(candidates) == 1:
            values[prop] = candidates[0]
            violations = catalogue.declaration.check_field(spec["record"], prop, candidates[0])
            if violations:
                issues.extend(f"{prop}: {v.reason}" for v in violations)
        elif len(candidates) > 1:
            issues.append(f"{prop}: ambiguous source ({len(candidates)} observations)")
    for rule in catalogue.declaration.kinds[spec["record"]].get("quality_relations", []):
        left, right = values.get(rule["left"]), values.get(rule["right"])
        if left is not None and right is not None and left > right:
            issues.append(rule["issue"])
    result = catalogue.component_classes[name](**values, sources=sources, issues=tuple(issues))
    logger.debug("TOPOLOGY2 component observed binding=%s sources=%s fields=%s issues=%s",
                 name, len(sources), sorted(values), issues)
    return result

