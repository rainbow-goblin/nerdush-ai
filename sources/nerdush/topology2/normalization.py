"""Execute schema-declared normalization independently of the old topology.

Collectors select source rows and assemble branches. This module is the one
place that selects field aliases, canonicalizes scalars and converts units.
Rules are data in YAML/schema.yml, never expressions evaluated as code.
The MAC helper was copied from topology/identity.py and tightened: no implicit
stringification, full syntax checking and no fabricated/padded address bytes.
IP handling deliberately retains device-local addresses; identity lookup
policy from the old topology must not discard observations in this graph.
"""

from __future__ import annotations

import ipaddress
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any
from uuid import UUID
from zoneinfo import ZoneInfo

from nerdush.discovery.pci import pci_address

if TYPE_CHECKING:
    from .schema import Declaration

OPERATIONS = frozenset({
    "interface_name", "basename", "iso_date", "uuid", "map", "scale", "ratio",
    "positive_int", "nonnegative_int", "reject_prefix", "lower", "mac",
    "parse_int", "multiply_by", "last_text", "remote_mount_path",
    "unavailable", "pci_address", "regex_group",
})
_MAC = re.compile(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}")
_MISSING = object()


class _Unavailable(ValueError):
    """A source observation exists but does not describe the requested attribute."""


@dataclass(frozen=True, slots=True)
class Normalized:
    """A new canonical value plus diagnostics; the input is never modified."""

    value: Any
    key: str | None = None
    issues: tuple[str, ...] = ()
    excluded: tuple[str, ...] = ()


def clean(value: Any) -> str:
    """Clean actual text without turning arbitrary objects into observations."""

    return re.sub(r"[\x00-\x1f\x7f]+", "", value).strip() if isinstance(value, str) else ""


def unspecified_address(value: Any) -> bool:
    """Recognize an IP sentinel without misclassifying DNS names or real addresses."""
    try:
        return ipaddress.ip_address(clean(value)).is_unspecified
    except ValueError:
        return False


def normalize_mac(value: Any) -> str | None:
    """Canonicalize a complete unicast MAC; refuse zero and malformed values."""

    text = clean(value).lower().replace("-", ":")
    if not _MAC.fullmatch(text) or text == "00:00:00:00:00:00" or int(text[:2], 16) & 1:
        return None
    return text


def normalize(
    value: Any, kind: str, declaration: Declaration | None = None, *,
    source: str | None = None, platform: str = "", path: str = "",
) -> Normalized:
    """Normalize any declared record using its optional source-specific profile.

    Without a profile the input already uses canonical field names, including
    values from future collectors. Unknown fields survive for the validator to
    reject. With a profile only explicitly mapped source fields are projected.
    Invalid conversions are reported and omitted, not silently guessed. Final
    required/type/platform validation remains the responsibility of merge().
    """

    if declaration is None:
        from .merge import default_declaration
        declaration = default_declaration()
    if kind not in declaration.kinds:
        raise ValueError(f"unknown record kind {kind}")
    rules = declaration.normalization
    issues: list[str] = []
    excluded: list[str] = []
    key = None
    profile = rules.get("profiles", {}).get(source, {}) if source else {}
    if source and not profile:
        raise ValueError(f"unknown normalization profile {source}")
    if profile and kind not in profile["kinds"]:
        raise ValueError(f"{source} cannot normalize {kind}")
    if profile and not isinstance(value, dict):
        return Normalized({}, issues=(f"{path or kind}: source is not a record",))
    if profile and isinstance(value, dict):
        if profile.get("key"):
            selected = _select(value, profile["key"], rules, issues, excluded, path or kind)
            if selected is not _MISSING:
                key = selected
        mapped = {}
        record_path = f"{path or kind}.{key}" if key else path or kind
        for name, rule in profile.get("fields", {}).items():
            if rule.get("platforms") and platform not in rule["platforms"]:
                continue
            rule = next((variant for variant in rule.get("variants", [])
                         if platform in variant["platforms"]), rule)
            if name not in declaration.kinds[kind]["fields"]:
                continue
            selected = _select(value, rule, rules, issues, excluded, f"{record_path}.{name}")
            if selected is not _MISSING:
                mapped[name] = selected
        classification = profile.get("classification")
        if classification:
            mapped[classification["field"]] = classify_record({**value, **mapped}, key, classification, platform)
        value = mapped
    result = _record(value, kind, declaration, issues, path or kind)
    if profile and isinstance(result, dict):
        # A damaged source field must not discard valid sibling observations.
        # Canonical writes remain strict and are still validated by merge().
        for name in list(result):
            violations = declaration.check_field(kind, name, result[name], f"{record_path}.{name}")
            if violations:
                issues.extend(f"{v.path}: {v.reason}" for v in violations)
                del result[name]
    return Normalized(result, key, tuple(issues), tuple(excluded))


def _get(row: Any, path: str) -> Any:
    """Read a configured source path; absent is distinct from false or zero."""

    for part in path.split("."):
        if not isinstance(row, dict) or part not in row:
            return _MISSING
        row = row[part]
    return row


def _select(row: dict, rule: dict, rules: dict, issues: list[str], excluded: list[str], path: str) -> Any:
    """Try declared aliases in order, applying only the declared operations."""

    for name in rule.get("from", []):
        candidate = _get(row, name)
        if candidate is _MISSING or candidate is None or candidate == "":
            continue
        if (rule.get("reject_placeholder") and isinstance(candidate, str)
                and clean(candidate).casefold() in rules["placeholders"]):
            continue
        try:
            for operation in rule.get("steps", []):
                candidate = _operation(candidate, operation, row, rules)
        except _Unavailable as exc:
            message = f"{path}: {exc}"
            issues.append(message)
            excluded.append(message)
            continue
        except (ValueError, TypeError, OverflowError, OSError) as exc:
            # Interface descriptions may be adapter models. They are merely
            # unsuccessful name candidates, not damaged observations.
            if not rule.get("candidate"):
                issues.append(f"{path}: {exc}")
            continue
        return candidate
    if "default" in rule:
        return rule["default"]
    fallback = rule.get("fallback")
    if fallback:
        index = _get(row, fallback["field"])
        if type(index) is int and index > 0:
            return f"{fallback['prefix']}{index}"
    return _MISSING


def _operation(value: Any, spec: dict, row: dict, rules: dict) -> Any:
    """Run one allow-listed operation, with exact numeric conversion by default."""

    operation = spec["op"]
    if operation == "unavailable":
        if value in spec["values"]:
            raise _Unavailable("source reports an unavailable value")
        return value
    if operation == "parse_int":
        if type(value) is int:
            return value
        if not isinstance(value, str) or not re.fullmatch(r"[+-]?\d+", value.strip()):
            raise ValueError("expected integer text")
        return int(value)
    if operation == "last_text":
        if not isinstance(value, list):
            raise ValueError("expected text list")
        texts = [clean(item) for item in value if isinstance(item, str)
                 and clean(item) and not clean(item).isdigit()]
        if not texts:
            raise ValueError("no text observation")
        return texts[-1]
    if operation == "multiply_by":
        factor = _get(row, spec["by"])
        if isinstance(factor, str) and re.fullmatch(r"\d+", factor.strip()):
            factor = int(factor)
        if type(value) is not int or type(factor) is not int or value < 0 or factor <= 0:
            raise ValueError("expected exact nonnegative integer and positive factor")
        return value * factor
    if operation == "interface_name":
        text = clean(value).split("@", 1)[0]
        if not re.fullmatch(rules.get("interface_name_pattern", r"^[A-Za-z][\w./+-]*$"), text):
            raise ValueError("not an interface name")
        return text
    if operation == "basename":
        text = clean(value)
        if not text:
            raise ValueError("empty device path")
        return PurePosixPath(text).name
    if operation == "remote_mount_path":
        text = clean(value)
        if text.startswith("//"):
            host, separator, path = text[2:].partition("/")
        elif text.startswith("["):
            host, separator, path = text.partition("]:")
        else:
            host, separator, path = text.partition(":")
        if not host or not separator or not path:
            raise ValueError("not a reported remote mount source")
        path = "/" + path.lstrip("/")
        return path
    if operation == "iso_date":
        if type(value) in (int, float) and math.isfinite(value):
            return datetime.fromtimestamp(value, ZoneInfo(spec["timezone"]) if spec.get("timezone") else UTC).date().isoformat()
        text = clean(value)
        if not text:
            raise ValueError("invalid date")
        for pattern in spec.get("formats", []):
            try:
                return datetime.strptime(text, pattern).date().isoformat()
            except ValueError:
                continue
        if spec.get("formats"):
            raise ValueError("date does not match declared calendar formats")
        return text
    if operation == "pci_address":
        return pci_address(clean(value))
    if operation == "regex_group":
        match = re.fullmatch(spec["pattern"], clean(value))
        if match is None:
            raise _Unavailable("source text does not declare this value")
        return match[spec["group"]]
    if operation == "uuid":
        parsed = UUID(clean(value))
        if parsed.int in {0, (1 << 128) - 1}:
            raise ValueError("placeholder UUID")
        return str(parsed)
    if operation == "map":
        if isinstance(value, bool) or value not in spec["values"]:
            raise ValueError("unmapped value")
        return spec["values"][value]
    if operation in {"scale", "ratio"}:
        divisor = spec.get("divisor", 1) if operation == "scale" else _get(row, spec["by"])
        if type(value) not in (int, float) or type(divisor) not in (int, float):
            raise ValueError("expected numeric operands")
        if not math.isfinite(value) or not math.isfinite(divisor) or divisor <= 0:
            raise ValueError("invalid numeric operands")
        number = Fraction(str(value)) * spec.get("multiplier", 1) / Fraction(str(divisor))
        if number.denominator != 1:
            raise ValueError("conversion is not an exact integer")
        return int(number)
    if operation == "mac":
        canonical = normalize_mac(value)
        if canonical is None:
            text = clean(value).lower().replace("-", ":")
            condition = (
                "wrong source type" if not isinstance(value, str)
                else "incomplete or malformed format" if not _MAC.fullmatch(text)
                else "zero address" if text == "00:00:00:00:00:00"
                else "broadcast address" if text == "ff:ff:ff:ff:ff:ff"
                else "multicast address"
            )
            raise ValueError(f"not a complete unicast MAC: {condition}")
        return canonical
    if operation == "nonnegative_int":
        if type(value) is not int or value < 0:
            raise ValueError("expected a nonnegative integer")
        return value
    if operation == "positive_int":
        if type(value) is not int or value <= 0:
            raise ValueError("expected a positive integer")
        return value
    if operation == "reject_prefix":
        text = clean(value)
        if any(text.startswith(prefix) for prefix in spec["prefixes"]):
            raise _Unavailable("hardware product contains OS text")
        return text
    if operation == "lower":
        return clean(value).lower()
    raise ValueError(f"unsupported normalization operation {operation}")


def classify_record(row: dict, key: str | None, spec: dict, platform: str) -> str:
    """Classify equipment from shared declared rules and source evidence."""

    # Canonical retained ifType and source aliases describe the same evidence.
    # Keep the input immutable and do not coerce strings/bools to numeric types.
    if "interface_type" not in row:
        reported_type = row.get("snmp_type", row.get("port_type", _MISSING))
        if reported_type is not _MISSING:
            row = {**row, "interface_type": reported_type}
    for rule in spec["rules"]:
        if rule.get("platforms") and platform not in rule["platforms"]:
            continue
        if "key_pattern" in rule and not re.search(rule["key_pattern"], key or ""):
            continue
        if "source_field" in rule:
            observed = _get(row, rule["source_field"])
            if "source_pattern" in rule:
                if not isinstance(observed, str) or not re.search(rule["source_pattern"], observed):
                    continue
            elif not any(type(observed) is type(value) and observed == value for value in rule["values"]):
                # Python considers True == 1; source evidence must retain its type.
                continue
        return rule["value"]
    return spec["default"]


def _family_allowed(value, declared, declaration):
    from nerdush.address_policy import allowed
    ipv6 = declaration.ipv6_enabled
    if declared in {"ipv4", "ipv6", "ip", "cidr", "ip_network"}:
        return allowed(value, ipv6)
    spec = declaration.kinds.get(declared, {})
    if not ipv6 and isinstance(value, dict) and any(value.get(field) in choices
            for field, choices in spec.get("ipv6_only_values", {}).items()):
        return False
    key = spec.get("address_family_field")
    return not key or not isinstance(value, dict) or allowed(value.get(key), ipv6)


def _record(value: Any, kind: str, declaration: Declaration, issues: list[str], path: str) -> Any:
    """Recursively normalize nested records and their declared collection keys."""

    if not isinstance(value, dict):
        return value  # validation will explain an incorrect shape
    fields = declaration.kinds[kind]["fields"]
    return {key: _field(item, fields.get(key, {}), declaration, issues, f"{path}.{key}")
            for key, item in value.items()}


def _field(value: Any, spec: dict, declaration: Declaration, issues: list[str], path: str) -> Any:
    """Canonicalize schema scalars while leaving invalid types visible to validation."""

    declared = spec.get("type", "")
    if declared in declaration.kinds:
        return _record(value, declared, declaration, issues, path)
    collection = re.fullmatch(r"(map|list)\[(?:str -> )?([\w]+)\]", declared)
    if collection:
        shape, item_type = collection.groups()
        if shape == "list" and isinstance(value, (list, tuple)):
            return [_field(item, {"type": item_type}, declaration, issues, f"{path}[{i}]")
                    for i, item in enumerate(value) if _family_allowed(item, item_type, declaration)]
        if shape == "map" and isinstance(value, dict):
            result = {}
            form = spec.get("key", {}).get("form")
            for key, item in value.items():
                if not _family_allowed(key, form, declaration) or not _family_allowed(item, item_type, declaration):
                    continue
                canonical = _field(key, {"type": form} if form in {"ipv4", "ip"} else {},
                                   declaration, issues, f"{path}.key")
                if form == "interface_name" and isinstance(key, str):
                    try:
                        canonical = _operation(key, {"op": "interface_name"}, {}, declaration.normalization)
                    except ValueError:
                        pass  # retain an invalid key for schema validation
                if canonical in result:
                    issues.append(f"{path}: normalization creates duplicate key {canonical}")
                    raise ValueError(issues[-1])
                result[canonical] = _field(item, {"type": item_type}, declaration, issues,
                                           f"{path}.{canonical}")
            return result
        return value
    if not _family_allowed(value, declared, declaration):
        return None
    policy = declaration.normalization.get("scalars", {}).get(declared, {})
    if isinstance(value, str) and policy.get("strip"):
        value = clean(value)
    if declared == "mac" and policy.get("canonical"):
        return normalize_mac(value) or value
    if declared in {"ipv4", "cidr", "ip", "ip_network"} and policy.get("canonical"):
        try:
            # Do not coerce integers/bools into IPv4 addresses.
            if not isinstance(value, str):
                return value
            parser = {"ipv4": ipaddress.IPv4Address, "cidr": ipaddress.IPv4Network,
                      "ip": ipaddress.ip_address, "ip_network": ipaddress.ip_network}[declared]
            return str(parser(value) if declared in {"ipv4", "ip"} else parser(value, strict=False))
        except ValueError:
            return value
    return value
