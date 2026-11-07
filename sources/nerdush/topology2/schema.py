"""Load the record declaration and check fragments against it.

The declaration lives in ``YAML/schema.yml`` so branches can be added
without touching code. Everything it can express is checked here: field types,
required fields, "one of" rules, collection key shape and platform
applicability. A fragment that fails is never merged.
"""

from __future__ import annotations

import ipaddress
import math
import re
from copy import deepcopy
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

from .normalization import OPERATIONS, normalize_mac

_PLACEHOLDER = {
    "1234567890", "01234567890123456789ab", "0123456789", "to be filled by o.e.m.",
    "default string", "none", "na", "", "unknown", "system serial number", "not specified",
}


class SchemaError(RuntimeError):
    """The declaration itself is unusable."""


@dataclass(frozen=True, slots=True)
class Violation:
    path: str
    reason: str


def _is_scalar_ok(kind: str, value: Any) -> bool:
    if kind == "str":
        return isinstance(value, str) and value != ""
    if kind == "text":
        return isinstance(value, str)
    if kind == "float":
        return type(value) is float and math.isfinite(value)
    if kind == "decimal":
        return type(value) is Decimal and value.is_finite()
    if kind == "int":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "bool":
        return isinstance(value, bool)
    if kind == "mac":
        return isinstance(value, str) and normalize_mac(value) == value
    if kind in {"ipv4", "ipv6", "ip"}:
        if not isinstance(value, str):
            return False
        try:
            {"ipv4": ipaddress.IPv4Address, "ipv6": ipaddress.IPv6Address,
             "ip": ipaddress.ip_address}[kind](value)
        except (ValueError, TypeError):
            return False
        return True
    if kind in {"cidr", "ip_network"}:
        if not isinstance(value, str):
            return False
        try:
            (ipaddress.IPv4Network if kind == "cidr" else ipaddress.ip_network)(value, strict=False)
        except (ValueError, TypeError):
            return False
        return True
    if kind in {"path", "url", "iso8601"}:
        return isinstance(value, str) and value != ""
    return False


class Declaration:
    """The parsed record declaration."""

    def __init__(self, document: dict[str, Any]) -> None:
        self.ipv6_enabled = True  # Runtime policy is injected on an isolated declaration.
        kinds = document.get("kinds")
        if not isinstance(kinds, dict) or not kinds:
            raise SchemaError("schema.yml has no kinds")
        kinds = deepcopy(kinds)
        self.kinds: dict[str, dict[str, Any]] = kinds
        # Projection containers reuse canonical fields, including future schema additions.
        for name, kind in kinds.items():
            shape = kind.get("fields_from")
            if shape is None:
                continue
            if (not isinstance(shape, dict) or set(shape) != {"kind", "exclude"}
                    or shape["kind"] not in kinds or shape["kind"] == name
                    or not isinstance(shape["exclude"], list)):
                raise SchemaError(f"{name}: invalid fields_from declaration")
            selected = {field: deepcopy(spec) for field, spec in kinds[shape["kind"]]["fields"].items()
                        if field not in shape["exclude"]}
            for spec in selected.values():
                for flag in ("required", "constructor_required", "construct", "default"):
                    spec.pop(flag, None)
            kind["fields"] = {**selected, **kind.get("fields", {})}
        self.scalars: set[str] = set(document.get("scalars") or [])
        self.query_aliases = deepcopy(document.get("query_aliases") or {})
        for owner, aliases in self.query_aliases.items():
            if owner not in kinds:
                raise SchemaError("unknown query alias owner")
            for field, spec in aliases.items():
                self._check_spec(owner, field, spec)
                target = spec.get("alias_of")
                if target is not None:
                    if not isinstance(target, str):
                        raise SchemaError(f"{owner}.{field}: alias_of must name a field")
                    target_spec = kinds[owner]["fields"].get(target)
                    if (field in kinds[owner]["fields"] or target == field
                            or (target != "key" and target_spec is None)
                            or spec["type"] != (target_spec["type"] if target_spec else "str")):
                        raise SchemaError(f"{owner}.{field}: invalid read-only field alias")
                    if target_spec:
                        for constraint in ("ref", "unit", "range", "values", "unknown_values"):
                            if constraint in spec and spec[constraint] != target_spec.get(constraint):
                                raise SchemaError(f"{owner}.{field}: alias cannot change {constraint}")
                        inherited = {key: value for key, value in target_spec.items()
                                     if key not in {"required", "constructor_required", "construct", "default"}}
                        aliases[field] = spec = {**inherited, **spec}
                dependencies = spec.get("dependencies", [])
                if not isinstance(dependencies, list) or any(name not in kinds[owner]["fields"] and name != "key" for name in dependencies):
                    raise SchemaError(f"{owner}.{field}: invalid query alias dependencies")
        for name, kind in kinds.items():
            if "source" in kind and (not isinstance(kind["source"], str) or not kind["source"].strip()):
                raise SchemaError(f"{name}: source must be nonempty text")
            fields = kind.get("fields")
            if not isinstance(fields, dict):
                raise SchemaError(f"{name}: no fields")
            if kind.get("address_family_field") is not None and kind["address_family_field"] not in fields:
                raise SchemaError(f"{name}: address_family_field must name a declared field")
            if not isinstance(kind.get("ipv6_only_values", {}), dict) or any(
                    field not in fields or not isinstance(values, list)
                    for field, values in kind.get("ipv6_only_values", {}).items()):
                raise SchemaError(f"{name}: ipv6_only_values must map declared fields to lists")
            for field_name, spec in fields.items():
                self._check_spec(name, field_name, spec)
            if kind.get("acquisition_field") is not None:
                acquisition = fields.get(kind["acquisition_field"], {}).get("type")
                if (not kind.get("source") or acquisition not in kinds
                        or kinds[acquisition]["fields"].get("state", {}).get("type") != "str"):
                    raise SchemaError(f"{name}: acquisition_field requires a source and typed acquisition state")
            complete = kind.get("complete_fields", [])
            if (not isinstance(complete, list) or any(not isinstance(x, str) or x not in fields for x in complete)
                    or len(set(complete)) != len(complete)):
                raise SchemaError(f"{name}: complete_fields must contain unique declared fields")
            typed_fields = kind.get("typed_fields", {})
            if not isinstance(typed_fields, dict):
                raise SchemaError(f"{name}: typed_fields must be a mapping")
            for field_name, selector in typed_fields.items():
                if (field_name not in fields or not isinstance(selector, dict)
                        or set(selector) != {"by", "types"}
                        or not isinstance(selector["by"], str)
                        or fields.get(selector.get("by"), {}).get("type") != "enum"
                        or not isinstance(selector.get("types"), dict)
                        or set(selector["types"]) != set(fields[selector["by"]].get("values", []))
                        or any(t not in self.scalars for t in selector["types"].values())):
                    raise SchemaError(f"{name}.{field_name}: invalid family-dependent type")
            relations = kind.get("quality_relations", [])
            if not isinstance(relations, list):
                raise SchemaError(f"{name}: quality_relations must be a list")
            for relation in relations:
                if (not isinstance(relation, dict) or set(relation) != {"left", "right", "issue"}
                        or any(fields.get(relation.get(side), {}).get("type") not in {"int", "float"}
                               for side in ("left", "right"))
                        or not isinstance(relation.get("issue"), str) or not relation["issue"]):
                    raise SchemaError(f"{name}: invalid quality relation")
        self.normalization = deepcopy(document.get("normalization") or {})
        self._check_normalization()
        self.inventory_extensions = deepcopy(document.get("inventory_extensions") or {})
        if self.inventory_extensions:
            extension = self.inventory_extensions
            for key in ("sensitive_field_pattern", "safe_fact_pattern", "sensitive_value_pattern"):
                if not isinstance(extension.get(key), str):
                    raise SchemaError(f"inventory_extensions.{key}: expected regex string")
                try:
                    re.compile(extension[key])
                except re.error as exc:
                    raise SchemaError(f"inventory_extensions.{key}: invalid regex") from exc
            for key in ("checkmk_roots", "identity_fields"):
                if not isinstance(extension.get(key), list) or any(not isinstance(value, str) for value in extension[key]):
                    raise SchemaError(f"inventory_extensions.{key}: expected string list")
            if not isinstance(extension.get("additional_source_roots"), dict) or any(not isinstance(value, list) or any(not isinstance(item, str) for item in value) for value in extension["additional_source_roots"].values()):
                raise SchemaError("inventory_extensions.additional_source_roots: expected string lists")
            excluded = extension.get("excluded_source_roots", {})
            if (not isinstance(excluded, dict)
                    or any(not isinstance(source, str) or not isinstance(roots, list)
                           or any(not isinstance(root, str) or not root for root in roots)
                           for source, roots in excluded.items())):
                raise SchemaError("inventory_extensions.excluded_source_roots: expected non-empty string lists")
        self.host_classification = deepcopy(document.get("host_classification") or {})
        if self.host_classification:
            policy = self.host_classification
            expected = {"product_rules", "platform_values", "device_values", "virtual_manufacturers",
                        "virtual_device_values", "physical_device_values", "rack_family", "rack_chassis", "hardware_evidence"}
            if set(policy) != expected:
                raise SchemaError("invalid host classification standard")
            platforms = self.kinds["Host"]["fields"]["platform"]["values"]
            devices = self.kinds["Host"]["fields"]["device_type"]["values"]
            if (set(policy["platform_values"]) - set(platforms)
                    or set(policy["device_values"]) - set(devices)
                    or any(not isinstance(rule.get("contains"), str) or rule.get("platform") not in platforms
                           or ("device_type" in rule and rule["device_type"] not in devices)
                           for rule in policy["product_rules"])):
                raise SchemaError("unknown host classification value")
            evidence = policy["hardware_evidence"]
            try:
                if (not isinstance(evidence, dict) or set(evidence) != {"physical_vendors", "guest_roles", "host_roles", "rules"}
                        or not isinstance(evidence["physical_vendors"], str) or not evidence["physical_vendors"]
                        or not isinstance(evidence["rules"], list) or not evidence["rules"]):
                    raise ValueError("invalid hardware evidence declaration")
                re.compile(evidence["physical_vendors"])
                for key in ("guest_roles", "host_roles"):
                    if not isinstance(evidence[key], list) or not evidence[key] or any(not isinstance(item, str) or not item for item in evidence[key]):
                        raise ValueError("invalid virtualization roles")
                for rule in evidence["rules"]:
                    if (not isinstance(rule, dict) or set(rule) - {"placement", "role", "known_vendor", "match"}
                            or rule.get("placement") not in {"physical", "virtual"}
                            or ("role" in rule and rule["role"] not in devices)
                            or ("known_vendor" in rule and type(rule["known_vendor"]) is not bool)
                            or not isinstance(rule.get("match"), dict) or not rule["match"]):
                        raise ValueError("invalid hardware evidence rule")
                    for field, condition in rule["match"].items():
                        if field not in {"vendor", "model", "family", "form_factor", "text"} or not isinstance(condition, dict):
                            raise ValueError("invalid hardware evidence field")
                        if set(condition) == {"pattern"} and isinstance(condition["pattern"], str) and condition["pattern"]:
                            re.compile(condition["pattern"])
                        elif (set(condition) == {"values"} and isinstance(condition["values"], list) and condition["values"]
                              and all(isinstance(item, str) and item for item in condition["values"])):
                            pass
                        else:
                            raise ValueError("invalid hardware evidence condition")
            except (ValueError, TypeError, re.error) as exc:
                raise SchemaError(f"host classification: {exc}") from exc
        self.indexing = deepcopy(document.get("indexing") or {})
        self._check_indexing()
        self.identity = deepcopy(document.get("identity") or {})
        self._check_identity()
        self.reference_links = deepcopy(document.get("reference_links") or [])
        self._check_reference_links()
        self.storage_links = deepcopy(document.get("storage_links") or [])
        self._check_storage_links()

    def _storage_path(self, kind: str, path: str) -> tuple[str, dict]:
        """Resolve declared record fields only; references cannot execute Live."""
        if not isinstance(path, str) or not path or any(not p or p.startswith("_") for p in path.split(".")):
            raise SchemaError("storage reference needs a non-private field path")
        for index, name in enumerate(path.split(".")):
            spec = self.kinds.get(kind, {}).get("fields", {}).get(name)
            if spec is None:
                raise SchemaError(f"storage reference: {kind}.{name} is not declared")
            if index == len(path.split(".")) - 1:
                return kind, spec
            kind = spec["type"]
            if kind not in self.kinds:
                raise SchemaError("storage reference cannot traverse an unbound collection or scalar")

    def _check_storage_links(self) -> None:
        """Validate lossless aliases, endpoint contexts and acyclic dependencies."""
        edges, kind_edges = {}, {}
        text_types = {"str", "text", "enum", "mac", "ip", "ipv4", "ipv6", "path", "iso8601"}
        for name, kind in self.kinds.items():
            policy = kind.get("storage_aliases")
            if policy is None:
                continue
            if (not isinstance(policy, dict) or {'target', 'fields'} - set(policy)
                    or set(policy) - {'target', 'fields', 'when'}
                    or not isinstance(policy["target"], str)
                    or policy["target"] not in self.kinds or not isinstance(policy["fields"], dict)
                    or not policy["fields"] or kind.get("construction", {}).get("mutable", False)):
                raise SchemaError(f"{name}: invalid storage_aliases")
            if 'when' in policy:
                self._check_storage_values(name, policy['when'])
            for field, path in policy["fields"].items():
                source = kind["fields"].get(field)
                paths = path if isinstance(path, list) else [path]
                if (not paths or any(not isinstance(p, str) for p in paths)
                        or len(set(paths)) != len(paths)
                        or len({p.split('.')[-1] for p in paths}) != 1):
                    raise SchemaError(f"{name}.{field}: invalid storage alias fallback paths")
                for candidate in paths:
                    target_owner, target = self._storage_path(policy["target"], candidate)
                    if self.kinds[target_owner].get("construction", {}).get("mutable", False):
                        raise SchemaError(f"{name}.{field}: storage alias needs an immutable field owner")
                    if source is None or (source["type"] != target["type"]
                                         and not {source["type"], target["type"]} <= text_types):
                        raise SchemaError(f"{name}.{field}: incompatible storage alias type")
                    if source.get("unit") and target.get("unit") and source["unit"] != target["unit"]:
                        raise SchemaError(f"{name}.{field}: storage alias cannot change unit")
                    edges.setdefault((name, field), set()).add((target_owner, candidate.split('.')[-1]))
                    kind_edges.setdefault(name, set()).add(target_owner)
                if source.get("python_name", field) != field:
                    raise SchemaError(f"{name}.{field}: storage alias requires its declared Python name")
                targets = [policy['target'] + '.' + p for p in paths]
                source["storage_alias_of"] = targets if isinstance(path, list) else targets[0]
                source["storage_alias_conditional"] = True
                if 'when' in policy:
                    source['storage_alias_when'] = deepcopy(policy['when'])
        finished, active = set(), set()

        def visit_field(node):
            if node in active:
                raise SchemaError("cyclic storage aliases")
            if node in finished:
                return
            active.add(node)
            for target in edges.get(node, ()):
                visit_field(target)
            active.remove(node)
            finished.add(node)

        for node in edges:
            visit_field(node)
        finished, active = set(), set()

        def visit(kind):
            if kind in active:
                raise SchemaError("cyclic storage alias record dependencies")
            if kind in finished:
                return
            active.add(kind)
            for target in kind_edges.get(kind, ()):
                visit(target)
            active.remove(kind)
            finished.add(kind)

        for kind in kind_edges:
            visit(kind)
        if not isinstance(self.storage_links, list):
            raise SchemaError("storage_links must be a list")
        endpoints_seen = set()
        for rule in self.storage_links:
            required = {"owners", "source", "target", "identity"}
            if not isinstance(rule, dict) or required - set(rule) or set(rule) - required - {'target_values'}:
                raise SchemaError("invalid storage link rule")
            if not isinstance(rule["owners"], str) or "." in rule["owners"]:
                raise SchemaError("storage link owners must be a root collection")
            if not isinstance(rule["source"], str):
                raise SchemaError("storage link source must be a declared path")
            endpoint = rule["owners"], rule["source"]
            if endpoint in endpoints_seen:
                raise SchemaError("multiple storage bindings for one source collection")
            endpoints_seen.add(endpoint)
            _, owners = self._storage_path("Snapshot", rule["owners"])
            match = re.fullmatch(r"map\[str -> (\w+)\]", owners["type"])
            if match is None:
                raise SchemaError("storage link owners must be a declared record map")
            owner = match[1]
            endpoints = []
            for side in ("source", "target"):
                _, spec = self._storage_path(owner, rule[side])
                match = re.fullmatch(r"map\[str -> (\w+)\]", spec["type"])
                if match is None:
                    raise SchemaError("storage link endpoints must be owner-local record maps")
                endpoints.append(match[1])
            source, target = endpoints
            if self.kinds[source].get("storage_aliases", {}).get("target") != target:
                raise SchemaError("storage link target does not match the declared aliases")
            if (not isinstance(rule["identity"], list) or not rule["identity"]
                    or any(not isinstance(field, str) for field in rule["identity"])
                    or len(set(rule["identity"])) != len(rule["identity"])):
                raise SchemaError("storage link needs explicit identity context fields")
            for field in rule["identity"]:
                if field not in self.kinds[source]["fields"] or field not in self.kinds[target]["fields"]:
                    raise SchemaError("storage link identity field is not declared on both endpoints")
            if 'target_values' in rule:
                self._check_storage_values(target, rule['target_values'])

    def _check_storage_values(self, kind: str, values: dict) -> None:
        """Storage conditions are typed constants on declared scalar fields."""
        text_types = {'str', 'text', 'enum', 'mac', 'ip', 'ipv4', 'ipv6', 'path', 'iso8601'}
        if not isinstance(values, dict) or not values:
            raise SchemaError('storage condition needs declared scalar fields')
        for field, value in values.items():
            spec = self.kinds[kind]['fields'].get(field, {})
            expected = str if spec.get('type') in text_types else {'int': int, 'bool': bool}.get(spec.get('type'))
            if (expected is None or type(value) is not expected
                    or (spec.get('values') and value not in spec['values'])):
                raise SchemaError('storage condition has an undeclared field, type or enum value')

    def _check_normalization(self) -> None:
        """Reject malformed or executable source rules before a pass starts."""

        rules = self.normalization
        if not isinstance(rules, dict):
            raise SchemaError("normalization must be a mapping")
        try:
            re.compile(rules.get("interface_name_pattern", r"^[A-Za-z][\w./+-]*$"))
            placeholders = rules.get("placeholders", [])
            if not isinstance(placeholders, list) or any(not isinstance(x, str) for x in placeholders):
                raise ValueError("placeholders must be a list of strings")
            rules["placeholders"] = {x.casefold() for x in placeholders}
            for scalar, policy in rules.get("scalars", {}).items():
                if scalar not in self.scalars or not isinstance(policy, dict):
                    raise ValueError(f"unknown scalar policy {scalar}")
                if set(policy) - {"strip", "canonical"} or any(type(x) is not bool for x in policy.values()):
                    raise ValueError(f"invalid scalar policy {scalar}")
            reconciliation = rules.get("reconciliation", {})
            if (set(reconciliation) - {"identity_fields", "identity_aliases", "fallback_values", "equivalence", "diagnostic_fields", "specific_interface_kinds", "explicit_interface_types"}
                    or not isinstance(reconciliation.get("identity_fields", []), list)
                    or not isinstance(reconciliation.get("fallback_values", {}), dict)):
                raise ValueError("invalid reconciliation policy")
            aliases = reconciliation.get("identity_aliases", {})
            if (not isinstance(aliases, dict) or any(not isinstance(key, str)
                    or not isinstance(values, list) or any(not isinstance(value, str) for value in values)
                    for key, values in aliases.items())):
                raise ValueError("identity_aliases must map identity fields to explicit source field names")
            for key in ("diagnostic_fields", "specific_interface_kinds"):
                if not isinstance(reconciliation.get(key, []), list) or any(not isinstance(item, str) for item in reconciliation.get(key, [])):
                    raise ValueError(f"{key} must contain field names")
            if not isinstance(reconciliation.get("explicit_interface_types", []), list) or any(
                    type(item) is not int for item in reconciliation.get("explicit_interface_types", [])):
                raise ValueError("explicit_interface_types must contain integer ifType values")
            for policy in reconciliation.get("equivalence", []):
                if (not isinstance(policy.get("field"), str)
                        or policy.get("op") not in {"casefold", "quantized", "uuid_byte_order", "version_prefix", "product_family", "normalized_text"}
                        or (policy["op"] == "quantized" and
                            (type(policy.get("resolution")) is not int or policy["resolution"] <= 0
                             or not isinstance(policy.get("coarser_source"), str)))):
                    raise ValueError("invalid equivalence policy")
                if policy["op"] == "normalized_text":
                    if not isinstance(policy.get("substitutions"), list) or not policy["substitutions"]:
                        raise ValueError("normalized_text needs declared substitutions")
                    for step in policy["substitutions"]:
                        re.compile(step["pattern"])
                        if not isinstance(step.get("replace"), str):
                            raise ValueError("normalized_text replacement must be text")
                if policy["op"] == "product_family":
                    if not isinstance(policy.get("patterns"), list) or not policy["patterns"]:
                        raise ValueError("product_family needs declared patterns")
                    for pattern in policy["patterns"]:
                        re.compile(pattern)
            for name, profile in rules.get("profiles", {}).items():
                kinds = profile.get("kinds")
                if not isinstance(kinds, list) or not kinds or set(kinds) - set(self.kinds):
                    raise ValueError(f"{name}: unknown target kinds")
                fields = {field for kind in kinds for field in self.kinds[kind]["fields"]}
                selections = list(profile.get("fields", {}).values())
                for selection in list(selections):
                    selections.extend(selection.get("variants", []))
                if set(profile.get("fields", {})) - fields:
                    raise ValueError(f"{name}: unknown destination fields")
                if "key" in profile:
                    selections.append(profile["key"])
                for selection in selections:
                    if not isinstance(selection, dict) or set(selection) - {
                        "from", "steps", "default", "fallback", "reject_placeholder", "candidate", "platforms", "variants",
                    }:
                        raise ValueError(f"{name}: invalid selection rule")
                    if "platforms" in selection and (not isinstance(selection["platforms"], list)
                            or not selection["platforms"] or any(item not in self.kinds["Host"]["fields"]["platform"]["values"] for item in selection["platforms"])):
                        raise ValueError(f"{name}: invalid selection platforms")
                    if "variants" in selection and (not isinstance(selection["variants"], list)
                            or any(not isinstance(item, dict) or not item.get("platforms") for item in selection["variants"])):
                        raise ValueError(f"{name}: variants need platform selectors")
                    aliases = selection.get("from", [])
                    if not isinstance(aliases, list) or any(not isinstance(x, str) for x in aliases):
                        raise ValueError(f"{name}: aliases must be strings")
                    for step in selection.get("steps", []):
                        if not isinstance(step, dict) or step.get("op") not in OPERATIONS:
                            raise ValueError(f"{name}: unknown operation")
                        op = step["op"]
                        if op == "regex_group":
                            pattern = re.compile(step.get("pattern", ""))
                            if not step.get("pattern") or step.get("group") not in pattern.groupindex:
                                raise ValueError(f"{name}: regex_group needs a declared named group")
                        if op == "map" and not isinstance(step.get("values"), dict):
                            raise ValueError(f"{name}: map needs values")
                        if op == "unavailable" and not isinstance(step.get("values"), list):
                            raise ValueError(f"{name}: unavailable needs values")
                        if op == "iso_date" and "timezone" in step:
                            try:
                                ZoneInfo(step["timezone"])
                            except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
                                raise ValueError(f"{name}: invalid calendar timezone") from exc
                        if op == "iso_date" and "formats" in step and (not isinstance(step["formats"], list)
                                or any(not isinstance(item, str) or not item for item in step["formats"])):
                            raise ValueError(f"{name}: date formats must be strings")
                        if op in {"ratio", "multiply_by"} and not isinstance(step.get("by"), str):
                            raise ValueError(f"{name}: ratio needs a source divisor")
                        if op == "reject_prefix" and not isinstance(step.get("prefixes"), list):
                            raise ValueError(f"{name}: reject_prefix needs prefixes")
                        if op == "scale" and (type(step.get("divisor", 1)) not in (int, float)
                                               or step.get("divisor", 1) <= 0):
                            raise ValueError(f"{name}: invalid scale divisor")
                    fallback = selection.get("fallback")
                    if fallback and (set(fallback) != {"field", "prefix"}
                                     or any(not isinstance(x, str) for x in fallback.values())):
                        raise ValueError(f"{name}: invalid fallback")
                for field_name, selection in profile.get("fields", {}).items():
                    for step in selection.get("steps", []):
                        if "to_unit" in step:
                            for kind in kinds:
                                target = self.kinds[kind]["fields"].get(field_name)
                                if target and target.get("unit") != step["to_unit"]:
                                    raise ValueError(f"{name}.{field_name}: unit disagrees with destination")
                classification = profile.get("classification")
                if classification:
                    if "use" in classification:
                        shared = rules.get("classifications", {}).get(classification["use"])
                        if not isinstance(shared, dict) or set(classification) - {"use", "default"}:
                            raise ValueError(f"{name}: unknown shared classification")
                        classification = {**deepcopy(shared), **{k: v for k, v in classification.items() if k != "use"}}
                        profile["classification"] = classification
                    field = classification["field"]
                    for kind in kinds:
                        spec = self.kinds[kind]["fields"].get(field, {})
                        choices = spec.get("values", [])
                        values = [classification["default"]] + [x["value"] for x in classification["rules"]]
                        if spec.get("type") != "enum" or any(x not in choices for x in values):
                            raise ValueError(f"{name}: invalid classification destination")
                    for rule in classification["rules"]:
                        if "key_pattern" in rule:
                            re.compile(rule["key_pattern"])
                        if "source_pattern" in rule:
                            if "source_field" not in rule or "values" in rule:
                                raise ValueError(f"{name}: source pattern needs a field and no values")
                            re.compile(rule["source_pattern"])
                        elif "source_field" in rule and not isinstance(rule.get("values"), list):
                            raise ValueError(f"{name}: classification needs values")
        except (ValueError, TypeError, KeyError, AttributeError, re.error) as exc:
            raise SchemaError(f"normalization: {exc}") from exc

    def _check_indexing(self) -> None:
        """Validate scope and composite paths against the same record forms."""
        policy = self.indexing
        if not policy:
            return
        try:
            if set(policy) != {"version", "scalar_types", "scopes", "composites", "references"} or policy["version"] != 1:
                raise ValueError("invalid index standard")
            if (not isinstance(policy["scalar_types"], list)
                    or set(policy["scalar_types"]) - (self.scalars | {"enum"})
                    or not isinstance(policy["scopes"], list)
                    or len(set(policy["scopes"])) != len(policy["scopes"])):
                raise ValueError("invalid indexed scopes or scalar types")
            def resolve(kind, path, *, traverse_collections=True):
                names = path.split(".")
                for index, name in enumerate(names):
                    spec = self.kinds[kind]["fields"][name]
                    declared = spec["type"].removesuffix("?")
                    inner = re.fullmatch(r"(?:list|map)\[(?:str -> )?(\w+)\]", declared)
                    if inner and not traverse_collections:
                        if index != len(names) - 1:
                            raise ValueError("traverse collections through an indexed scope")
                        return declared
                    kind = inner[1] if inner else declared
                return kind
            scopes = {path: resolve("Snapshot", path) for path in policy["scopes"]}
            if any(kind not in self.kinds for kind in scopes.values()):
                raise ValueError("index scope requires records")
            for scope, composites in policy["composites"].items():
                if scope not in scopes:
                    raise ValueError("composite requires an indexed scope")
                for fields in composites:
                    if not isinstance(fields, list) or len(fields) < 2 or len(set(fields)) != len(fields):
                        raise ValueError("invalid composite fields")
                    for path in fields:
                        if resolve(scopes[scope], path, traverse_collections=False) not in policy["scalar_types"]:
                            raise ValueError("composite fields must be scalar")
            if set(policy["references"]) - {"by_name", "by_ip", "by_mac", "by_serial"}:
                raise ValueError("unknown reference namespace")
            for rules in policy["references"].values():
                for rule in rules:
                    if (set(rule) - {"scope", "fields", "short_names"}
                            or rule.get("scope") not in scopes or not isinstance(rule.get("fields"), list) or not rule["fields"]
                            or type(rule.get("short_names", False)) is not bool):
                        raise ValueError("invalid reference index rule")
                    for path in rule["fields"]:
                        if path != "key":
                            declared = resolve(scopes[rule["scope"]], path, traverse_collections=False)
                            if declared not in policy["scalar_types"] and not re.fullmatch(r"list\[(?:str|text|mac|ip|ipv4|ipv6)\]", declared):
                                raise ValueError("references require scalar values or scalar lists")
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise SchemaError(f"indexing: {exc}") from exc

    def _path_spec(self, path: str) -> dict:
        """Resolve declared host fields for persistence without executable paths."""
        kind = "Host"
        for part in path.split("."):
            spec = self.kinds.get(kind, {}).get("fields", {}).get(part)
            if not spec:
                raise ValueError(f"unknown retained path {path}")
            kind = spec["type"]
        return spec

    def _check_identity(self) -> None:
        """Reject unsupported MAC selection policies before registration starts."""

        try:
            if not isinstance(self.identity, dict) or set(self.identity) - {"mac_anchor", "entities", "context"}:
                raise ValueError("identity must declare mac_anchor and/or entities")
            policy = self.identity.get("mac_anchor", {})
            if not isinstance(policy, dict) or set(policy) - {"order", "preferred_interfaces"}:
                raise ValueError("invalid MAC anchor policy")
            order = policy.get("order", ["snmp_index", "natural_name"])
            if not isinstance(order, list) or len(order) != 2 or set(order) != {"snmp_index", "natural_name"}:
                raise ValueError("MAC order must contain snmp_index and natural_name once each")
            platforms = self.kinds.get("Host", {}).get("fields", {}).get("platform", {}).get("values", [])
            for platform, patterns in policy.get("preferred_interfaces", {}).items():
                if platform not in platforms or not isinstance(patterns, list):
                    raise ValueError("invalid platform or preferred interface patterns")
                for pattern in patterns:
                    if not isinstance(pattern, str):
                        raise TypeError("preferred interface patterns must be strings")
                    re.compile(pattern)
            self._check_entity_identities()
            for label, path in self.identity.get("context", {}).items():
                if not isinstance(label, str) or not label or label.startswith("_"):
                    raise ValueError("invalid global identity context label")
                _, spec = self._storage_path("Snapshot", path)
                if spec["type"].removesuffix("?") not in {"str", "int", "bool"}:
                    raise ValueError("identity context must select a static scalar")
                if any(label in rule["scope"] for rule in self.identity.get("entities", {}).values()):
                    raise ValueError("entity scopes cannot override identity context")
        except (ValueError, TypeError, AttributeError, re.error) as exc:
            raise SchemaError(f"identity: {exc}") from exc

    def _check_reference_links(self):
        """Validate declared exact-reference fields against indexed canonical rows."""
        if not isinstance(self.reference_links, list):
            raise SchemaError("reference_links must be a list")
        seen = set()
        for link in self.reference_links:
            required = {"path", "field", "relationship", "target"}
            if (not isinstance(link, dict) or not required <= set(link) or set(link) - required - {"same_scope"}
                    or link["path"] not in self.identity.get("entities", {})
                    or not re.fullmatch(r"[A-Z][A-Z0-9_]*", link["relationship"])
                    or link["relationship"].startswith("HAS_")
                    or link["relationship"] in {"LLDP", "IN_SUBNET", "CONFIGURED_FOR", "PROVIDES_CONFIG"}):
                raise SchemaError("invalid exact-reference relationship declaration")
            key = tuple(link[field] for field in sorted(required))
            if key in seen:
                raise SchemaError("duplicate exact-reference relationship declaration")
            seen.add(key)
            scopes = link.get("same_scope", [])
            available = set(self.identity["entities"][link["path"]]["scope"]) | set(self.identity.get("context", {}))
            if not isinstance(scopes, list) or any(not isinstance(scope, str) or scope not in available for scope in scopes):
                raise SchemaError("reference relationship requires declared identity scopes")
            kind = "Snapshot"
            for part in link["path"].split("."):
                declared = self.kinds[kind]["fields"][part]["type"].removesuffix("?")
                kind = re.sub(r"^(?:map\[str -> |list\[)(\w+)\]$", r"\1", declared)
            if (link["target"] not in self.kinds
                    or self.kinds[kind]["fields"].get(link["field"], {}).get("type") not in {"str", "list[str]"}):
                raise SchemaError("reference relationship requires a declared text or text-list field and target kind")

    def _check_entity_identities(self) -> None:
        """Check static identity operands against canonical kinds, never Live."""
        entities = self.identity.get("entities", {})
        if not isinstance(entities, dict):
            raise ValueError("entities must be a mapping of indexed record paths")
        scalar_types = {"str", "text", "int", "bool", "enum", "mac", "ip", "ipv4", "ipv6",
                        "ip_network", "cidr", "path", "url", "iso8601"}

        def traverse(path):
            kind, ancestors, key_type = "Snapshot", [], "str"
            for part in path.split("."):
                ancestors.append((kind, key_type))
                declared = self.kinds[kind]["fields"][part]["type"].removesuffix("?")
                collection = re.fullmatch(r"(list|map)\[(?:str -> )?(\w+)\]", declared)
                kind = collection[2] if collection else declared
                key_type = "int" if collection and collection[1] == "list" else "str"
            return kind, ancestors, key_type

        def operand_type(kind, ancestors, key_type, path):
            if not isinstance(path, str) or not path or any(p.startswith("_") for p in path.split(".")):
                raise ValueError("identity operand must name a static field")
            parts, parents = path.split("."), list(ancestors)
            if parts[0] == "host" and "host" not in self.kinds[kind]["fields"]:
                choices = [(k, t) for k, t in [*parents, (kind, key_type)] if k in {"Host", "MonitoringTarget"}]
                if not choices:
                    raise ValueError("identity operand has no host context")
                kind, key_type = choices[-1]
                parts = parts[1:]
            elif parts[0] == "parent":
                while parts and parts[0] == "parent":
                    kind, key_type = parents.pop()
                    parts = parts[1:]
            elif parts[0] in {k.lower() for k, _ in parents if k != "Snapshot"}:
                kind, key_type = next((k, t) for k, t in reversed(parents) if k.lower() == parts[0])
                parts = parts[1:]
            if parts == ["key"] and "key" not in self.kinds[kind]["fields"]:
                return key_type
            for i, part in enumerate(parts):
                declared = self.kinds[kind]["fields"][part]["type"].removesuffix("?")
                if i < len(parts) - 1 and declared not in self.kinds:
                    raise ValueError("identity operands cannot traverse collections")
                kind = declared
            return kind

        try:
            for path, rule in entities.items():
                if path not in self.indexing.get("scopes", []):
                    raise ValueError("entity identity requires an indexed record path")
                if (not isinstance(rule, dict) or set(rule) != {"key", "scope", "stability", "locators"}
                        or rule["stability"] not in {"native", "generation"}
                        or not isinstance(rule["key"], list) or not rule["key"]
                        or any(not isinstance(p, str) for p in rule["key"])
                        or len(set(rule["key"])) != len(rule["key"])
                        or not isinstance(rule["scope"], dict) or not isinstance(rule["locators"], dict)):
                    raise ValueError("invalid entity identity rule")
                kind, ancestors, key_type = traverse(path)
                for label in rule["scope"]:
                    if not isinstance(label, str) or not label or label.startswith("_"):
                        raise ValueError("invalid identity scope label")
                for field in [*rule["key"], *rule["scope"].values()]:
                    if operand_type(kind, ancestors, key_type, field) not in scalar_types:
                        raise ValueError("identity keys and scopes must be scalar")
                for namespace, locator in rule["locators"].items():
                    if (not isinstance(namespace, str) or not namespace or namespace.startswith("_")
                            or not isinstance(locator, dict) or set(locator) != {"fields", "normalize"}
                            or locator["normalize"] not in {"exact", "casefold", "dns", "mac", "ip"}
                            or not isinstance(locator["fields"], list) or not locator["fields"]):
                        raise ValueError("invalid entity locator")
                    for field in locator["fields"]:
                        declared = operand_type(kind, ancestors, key_type, field)
                        inner = re.fullmatch(r"list\[(\w+)\]", declared)
                        if (inner[1] if inner else declared) not in scalar_types:
                            raise ValueError("identity locators require scalars or scalar lists")
        except (KeyError, IndexError, StopIteration) as exc:
            raise ValueError("unknown entity identity field or owner") from exc

    # Produce an early failure for a malformed declaration.
    def _check_spec(self, kind: str, field: str, spec: Any) -> None:
        if not isinstance(spec, dict) or "type" not in spec:
            raise SchemaError(f"{kind}.{field}: no type")
        if "description" in spec and (not isinstance(spec["description"], str) or not spec["description"].strip()):
            raise SchemaError(f"{kind}.{field}: description must be nonempty text")
        declared = str(spec["type"])
        if "unknown_values" in spec:
            values = spec["unknown_values"]
            enum_values = declared == "enum" and isinstance(values, list) and all(
                value in spec.get("values", []) for value in values)
            numeric_values = declared in {"int", "float"} and isinstance(values, list) and all(
                type(value) in ({int} if declared == "int" else {int, float}) and math.isfinite(value)
                for value in values)
            text_values = declared == "str" and isinstance(values, list) and all(isinstance(value, str) for value in values)
            if not (enum_values or numeric_values or text_values):
                raise SchemaError(f"{kind}.{field}: unknown_values must match declared enum, numeric or string type")
        bounds = spec.get("range")
        if bounds is not None and (
            declared not in {"int", "float"} or not isinstance(bounds, list) or len(bounds) != 2
            or all(x is None for x in bounds)
            or any(x is not None and (type(x) not in {int, float} or not math.isfinite(x)) for x in bounds)
            or (all(x is not None for x in bounds) and bounds[0] > bounds[1])
        ):
            raise SchemaError(f"{kind}.{field}: invalid numeric range")
        if declared in self.scalars or declared == "enum":
            return
        inner = re.fullmatch(r"(?:list|map)\[(?:str -> )?([A-Za-z_0-9]+)\]", declared)
        target = inner.group(1) if inner else declared
        if target in self.scalars or target in self.kinds:
            return
        raise SchemaError(f"{kind}.{field}: unknown type {declared!r}")

    def platforms_of(self, kind: str) -> set[str] | None:
        declared = self.kinds.get(kind, {}).get("platforms")
        return set(declared) if declared else None

    def applies(self, kind: str, platform: str) -> bool:
        allowed = self.platforms_of(kind)
        return allowed is None or platform in allowed

    def path_applies(self, path: str, platform: str) -> bool:
        """Check every declared owner/item kind before collecting a branch.

        Wildcards traverse collections, not a second set of platform rules.
        Unknown platforms retain observations until classification is available.
        Unknown paths remain configuration errors rather than normal skips.
        """

        kind = "Host"
        applicable = True
        for part in path.split("."):
            if part in {"", "*"}:
                continue
            spec = self.kinds.get(kind, {}).get("fields", {}).get(part)
            if spec is None:
                raise SchemaError(f"{path}: {kind} does not declare {part}")
            declared = spec["type"]
            inner = re.fullmatch(r"(?:list|map)\[(?:str -> )?([A-Za-z_0-9]+)\]", declared)
            kind = inner.group(1) if inner else declared
            if platform not in {"", "unknown"} and kind in self.kinds:
                applicable = applicable and self.applies(kind, platform)
        return applicable

    # Produce the violations of one record against its declared kind.
    def check_record(self, kind: str, value: Any, path: str = "", platform: str = "") -> list[Violation]:
        spec = self.kinds.get(kind)
        if spec is None:
            return [Violation(path, f"unknown kind {kind}")]
        if not isinstance(value, dict):
            return [Violation(path, f"{kind} is not a record")]
        if kind == "Host" and not platform and value.get("platform") != "unknown":
            platform = value.get("platform", "")
        if platform and not self.applies(kind, platform):
            return [Violation(path, f"{kind} does not apply to {platform}")]
        out: list[Violation] = []
        fields: dict[str, Any] = spec["fields"]
        for name in set(value) - set(fields):
            out.append(Violation(f"{path}.{name}".lstrip("."), "field not declared"))
        for name, field_spec in fields.items():
            if name not in value:
                if field_spec.get("required"):
                    out.append(Violation(f"{path}.{name}".lstrip("."), "required field missing"))
                continue
            out.extend(self._check_value(field_spec, value[name], f"{path}.{name}".lstrip("."), platform))
        for group in spec.get("require_one_of") or []:
            if not any(name in value for name in group):
                out.append(Violation(path, f"one of {sorted(group)} is required"))
        for name, selector in spec.get("typed_fields", {}).items():
            family = value.get(selector["by"])
            selected_type = selector["types"].get(family) if isinstance(family, str) else None
            if name in value and selected_type:
                out.extend(self._check_value({"type": selected_type}, value[name],
                                             f"{path}.{name}".lstrip("."), platform))
        return out

    # Produce the violations of a branch against the field that declares it.
    def check_field(self, kind: str, field: str, value: Any, path: str = "", platform: str = "") -> list[Violation]:
        spec = (self.kinds.get(kind, {}).get("fields") or {}).get(field)
        if spec is None:
            return [Violation(path, f"{kind} does not declare {field}")]
        return self._check_value(spec, value, path, platform)

    def _check_value(self, spec: dict[str, Any], value: Any, path: str, platform: str = "") -> list[Violation]:
        declared = str(spec["type"])
        if declared == "enum":
            allowed = spec.get("values") or []
            return [] if value in allowed else [Violation(path, f"not one of {allowed}")]
        inner = re.fullmatch(r"list\[([A-Za-z_0-9]+)\]", declared)
        if inner:
            if not isinstance(value, list):
                return [Violation(path, "not a list")]
            out: list[Violation] = []
            for index, item in enumerate(value):
                out.extend(self._check_value({"type": inner.group(1)}, item, f"{path}[{index}]", platform))
            return out
        inner = re.fullmatch(r"map\[str -> ([A-Za-z_0-9]+)\]", declared)
        if inner:
            if not isinstance(value, dict):
                return [Violation(path, "not a map")]
            out = []
            pattern = (spec.get("key") or {}).get("pattern")
            form = (spec.get("key") or {}).get("form")
            for key, item in value.items():
                if not isinstance(key, str) or not key:
                    out.append(Violation(path, "collection key is not a nonempty string"))
                elif form in {"ipv4", "ip"} and not _is_scalar_ok(form, key):
                    out.append(Violation(f"{path}.{key}", "key is not an IP address"))
                elif form == "interface_name" and not re.fullmatch(
                    self.normalization.get("interface_name_pattern", r"^[A-Za-z][\w./+-]*$"), key,
                ):
                    out.append(Violation(f"{path}.{key}", "key is not an interface name"))
                if pattern and not re.fullmatch(pattern, str(key)):
                    out.append(Violation(f"{path}.{key}", "key does not match the declared form"))
                if form in {"ipv4", "ip"} and _is_scalar_ok(form, key) and isinstance(item, dict):
                    prefix = item.get("prefix")
                    if type(prefix) is int and not 0 <= prefix <= ipaddress.ip_address(key).max_prefixlen:
                        out.append(Violation(f"{path}.{key}.prefix", "prefix exceeds address family width"))
                out.extend(self._check_value({"type": inner.group(1)}, item, f"{path}.{key}", platform))
            return out
        if declared in self.kinds:
            return self.check_record(declared, value, path, platform)
        if not _is_scalar_ok(declared, value):
            return [Violation(path, f"not a {declared}")]
        if spec.get("placeholder_reject") and str(value).strip().casefold() in self.normalization.get("placeholders", _PLACEHOLDER):
            return [Violation(path, "placeholder value")]
        if spec.get("pattern") and not re.fullmatch(spec["pattern"], str(value)):
            return [Violation(path, "value does not match the declared form")]
        bounds = spec.get("range")
        if bounds and ((bounds[0] is not None and value < bounds[0])
                       or (bounds[1] is not None and value > bounds[1])):
            return [Violation(path, f"outside {bounds}")]
        return []


def load_declaration(path: str | Path) -> Declaration:
    document = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise SchemaError("schema.yml is not a mapping")
    return Declaration(document)

