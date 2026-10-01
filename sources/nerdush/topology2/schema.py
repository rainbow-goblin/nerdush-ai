"""Load the record declaration and check fragments against it.

The declaration lives in ``topology2/schema.yml`` so branches can be added
without touching code. Everything it can express is checked here: field types,
required fields, "one of" rules, collection key shape and platform
applicability. A fragment that fails is never merged.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

_MAC = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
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
    if kind == "int":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "bool":
        return isinstance(value, bool)
    if kind == "mac":
        return isinstance(value, str) and bool(_MAC.match(value))
    if kind == "ipv4":
        try:
            ipaddress.IPv4Address(value)
        except Exception:
            return False
        return True
    if kind == "cidr":
        try:
            ipaddress.IPv4Network(value, strict=False)
        except Exception:
            return False
        return True
    if kind in {"path", "url", "iso8601"}:
        return isinstance(value, str) and value != ""
    return False


class Declaration:
    """The parsed record declaration."""

    def __init__(self, document: dict[str, Any]) -> None:
        kinds = document.get("kinds")
        if not isinstance(kinds, dict) or not kinds:
            raise SchemaError("schema.yml has no kinds")
        self.kinds: dict[str, dict[str, Any]] = kinds
        self.scalars: set[str] = set(document.get("scalars") or [])
        for name, kind in kinds.items():
            fields = kind.get("fields")
            if not isinstance(fields, dict):
                raise SchemaError(f"{name}: no fields")
            for field_name, spec in fields.items():
                self._check_spec(name, field_name, spec)

    # Produce an early failure for a malformed declaration.
    def _check_spec(self, kind: str, field: str, spec: Any) -> None:
        if not isinstance(spec, dict) or "type" not in spec:
            raise SchemaError(f"{kind}.{field}: no type")
        declared = str(spec["type"])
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

    # Produce the violations of one record against its declared kind.
    def check_record(self, kind: str, value: Any, path: str = "", platform: str = "") -> list[Violation]:
        spec = self.kinds.get(kind)
        if spec is None:
            return [Violation(path, f"unknown kind {kind}")]
        if not isinstance(value, dict):
            return [Violation(path, f"{kind} is not a record")]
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
            for key, item in value.items():
                if pattern and not re.fullmatch(pattern, str(key)):
                    out.append(Violation(f"{path}.{key}", "key does not match the declared form"))
                out.extend(self._check_value({"type": inner.group(1)}, item, f"{path}.{key}", platform))
            return out
        if declared in self.kinds:
            return self.check_record(declared, value, path, platform)
        if not _is_scalar_ok(declared, value):
            return [Violation(path, f"not a {declared}")]
        if spec.get("placeholder_reject") and str(value).strip().lower() in _PLACEHOLDER:
            return [Violation(path, "placeholder value")]
        if spec.get("pattern") and not re.fullmatch(spec["pattern"], str(value)):
            return [Violation(path, "value does not match the declared form")]
        bounds = spec.get("range")
        if bounds and not bounds[0] <= value <= bounds[1]:
            return [Violation(path, f"outside {bounds}")]
        return []


def load_declaration(path: str | Path) -> Declaration:
    document = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise SchemaError("schema.yml is not a mapping")
    return Declaration(document)
