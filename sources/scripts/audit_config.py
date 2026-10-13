#!/usr/bin/env python3
"""Audit config.yml against the declared settings models.

Reports three classes of drift that pydantic cannot surface on its own, because
the settings models inherit the default ``extra="ignore"`` behaviour:

  orphan   a key in config.yml that no model declares; silently discarded at
           load time, so a typo behaves exactly like a correct value
  dead     a declared field that nothing in the tree ever reads
  default  a key whose value merely restates the model default; it costs review
           attention without changing behaviour

Exit code is non-zero only for orphan and dead findings. Default-valued keys are
reported for information, since keeping a few of them documented is legitimate.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from collections.abc import Mapping, MutableMapping
from typing import Any, get_args, get_origin

from pydantic import BaseModel

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import yaml  # noqa: E402

from nerdush.config import Settings  # noqa: E402

_READ_GLOBS = ("*.py", "*.yml")
_SKIP_PARTS = ("__pycache__", ".git")


# Check whether mapping.
def _is_mapping(annotation: Any) -> bool:
    origin = get_origin(annotation)
    if origin in (dict, Mapping, MutableMapping):
        return True
    return any(_is_mapping(arg) for arg in (get_args(annotation) or ()))


# Produce model of for this module's workflow.
def _model_of(annotation: Any) -> type[BaseModel] | None:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    for arg in getattr(annotation, "__args__", ()) or ():
        found = _model_of(arg)
        if found is not None:
            return found
    return None


# Produce walk for this module's workflow.
def _walk(data: Any, model: type[BaseModel], prefix: str, orphans: list[str],
          defaults: list[str]) -> None:
    if not isinstance(data, dict):
        return
    fields = model.model_fields
    for key, value in data.items():
        path = f"{prefix}.{key}" if prefix else str(key)
        field = fields.get(str(key))
        if field is None:
            alias_hit = next(
                (f for f in fields.values() if f.alias == str(key)), None
            )
            if alias_hit is None:
                if model.model_config.get("extra") == "allow":
                    continue
                orphans.append(path)
                continue
            field = alias_hit
        child = _model_of(field.annotation)
        if child is not None and isinstance(value, dict):
            if _is_mapping(field.annotation):
                # A named catalog such as llm.models: the map keys are user
                # chosen identifiers, not declared fields.
                for name, item in value.items():
                    _walk(item, child, f"{path}.{name}", orphans, defaults)
            else:
                _walk(value, child, path, orphans, defaults)
            continue
        default = field.get_default(call_default_factory=True)
        if default is not None and value == default:
            defaults.append(path)


# Produce sources for this module's workflow.
def _sources() -> str:
    chunks: list[str] = []
    for pattern in _READ_GLOBS:
        for path in REPO_ROOT.rglob(pattern):
            if any(part in _SKIP_PARTS for part in path.parts):
                continue
            if path.name in {"config.py", "config.yml", "config.yml.orig"}:
                continue
            chunks.append(path.read_text(encoding="utf-8", errors="ignore"))
    config_py = (REPO_ROOT / "nerdush" / "config.py").read_text()
    chunks.append(config_py)
    return "\n".join(chunks)


# Produce declared for this module's workflow.
def _declared(model: type[BaseModel], seen: set[type[BaseModel]]) -> set[str]:
    if model in seen:
        return set()
    seen.add(model)
    names: set[str] = set()
    for name, field in model.model_fields.items():
        names.add(name)
        child = _model_of(field.annotation)
        if child is not None:
            names |= _declared(child, seen)
    return names


# Produce declaration lines for this module's workflow.
def _declaration_lines(name: str, config_py: str) -> set[int]:
    pattern = re.compile(rf"^\s*{re.escape(name)}\s*:")
    return {
        index
        for index, line in enumerate(config_py.splitlines(), 1)
        if pattern.match(line)
    }


# Run the command-line entry point for this module.
def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default=str(REPO_ROOT / "config.yml"))
    parser.add_argument("--show-defaults", action="store_true")
    args = parser.parse_args()

    data = yaml.safe_load(Path(args.config).read_text()) or {}
    orphans: list[str] = []
    defaults: list[str] = []
    _walk(data, Settings, "", orphans, defaults)

    corpus = _sources()
    config_py = (REPO_ROOT / "nerdush" / "config.py").read_text()
    config_lines = config_py.splitlines()

    dead: list[str] = []
    for name in sorted(_declared(Settings, set())):
        skip = _declaration_lines(name, config_py)
        outside = len(
            re.findall(rf"\b{re.escape(name)}\b", corpus)
        ) - sum(
            len(re.findall(rf"\b{re.escape(name)}\b", config_lines[i - 1]))
            for i in skip
        )
        if outside <= 0:
            dead.append(name)

    print(f"config:   {args.config}")
    print(f"orphans:  {len(orphans)}")
    for path in orphans:
        print(f"    {path}")
    print(f"dead:     {len(dead)}")
    for name in dead:
        print(f"    {name}")
    print(f"defaults: {len(defaults)} keys restate the model default")
    if args.show_defaults:
        for path in defaults:
            print(f"    {path}")

    return 1 if orphans or dead else 0


if __name__ == "__main__":
    raise SystemExit(main())
