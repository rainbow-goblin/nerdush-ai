#!/usr/bin/env python3
"""Audit config.yml against the declared settings models.

Reports three classes of drift that pydantic cannot surface on its own, because
the settings models inherit the default ``extra="ignore"`` behaviour:

  orphan   a key in config.yml that no model declares; silently discarded at
           load time, so a typo behaves exactly like a correct value
  review   a declared field without a runtime syntax reference; advisory only
  default  a key whose value merely restates the model default; it costs review
           attention without changing behaviour

Only orphan keys fail the audit. Static references do not prove operational use,
and missing references do not prove a field is dead: validators, model dumps and
framework callbacks may read settings indirectly. Review findings retain full
schema paths and exclude comments, tests and unreachable application modules.
"""

from __future__ import annotations

import argparse
import ast
import importlib.util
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


def runtime_sources(root: Path = REPO_ROOT) -> tuple[dict[str, Path], set[str]]:
    """Conservatively follow runtime imports, CLIs and YAML adapter references.

    Imports under TYPE_CHECKING and optional branches count as edges. A module
    candidate is never permission to delete an externally imported public API.
    """
    modules, trees = {}, {}
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root)
        if any(part in {"tests", "__pycache__", ".git"} for part in relative.parts):
            continue
        parts = list(relative.with_suffix("").parts)
        if parts[-1] == "__init__":
            parts.pop()
        name = ".".join(parts)
        modules[name], trees[name] = path, ast.parse(path.read_text())
    edges = {name: set() for name in modules}
    roots = {name for name in modules if name == "bot" or name.startswith("scripts.")}

    def add(target: str, destinations: set[str]) -> None:
        for end in range(1, len(target.split(".")) + 1):
            parent = ".".join(target.split(".")[:end])
            if parent in modules:
                destinations.add(parent)

    for name, tree in trees.items():
        package = name if modules[name].name == "__init__.py" else name.rpartition(".")[0]
        # Importing a submodule executes its parent packages first.
        if package:
            add(package, edges[name])
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    add(alias.name, edges[name])
            elif isinstance(node, ast.ImportFrom):
                target = node.module or ""
                if node.level:
                    target = importlib.util.resolve_name("." * node.level + target, package)
                add(target, edges[name])
                for alias in node.names:
                    add(target + "." + alias.name, edges[name])
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                value = node.value.split(":", 1)[0]
                if re.fullmatch(r"nerdush(?:\.[A-Za-z_]\w*)+", value):
                    add(value, edges[name])
            elif isinstance(node, ast.Compare) and isinstance(node.left, ast.Name) and node.left.id == "__name__":
                if any(isinstance(item, ast.Constant) and item.value == "__main__" for item in node.comparators):
                    roots.add(name)

    def dynamic(value: Any) -> None:
        if isinstance(value, dict):
            for child in value.values():
                dynamic(child)
        elif isinstance(value, list):
            for child in value:
                dynamic(child)
        elif isinstance(value, str) and re.fullmatch(r"nerdush(?:\.[A-Za-z_]\w*)+:[A-Za-z_]\w*", value):
            add(value.split(":", 1)[0], roots)

    for path in sorted((root / "YAML").rglob("*.yml")):
        dynamic(yaml.safe_load(path.read_text()))
    pending, reached = list(roots), set()
    while pending:
        name = pending.pop()
        if name not in reached:
            reached.add(name)
            pending.extend(edges[name] - reached)
    return modules, reached


def runtime_references(paths: list[Path]) -> set[str]:
    """Collect syntax references, excluding declaration names and prose."""
    found = set()
    for path in paths:
        tree = ast.parse(path.read_text())
        nodes = ast.walk(tree)
        if path.name == "config.py":
            # Settings declarations are not consumers; loader/validator bodies are.
            nodes = (child for node in ast.walk(tree)
                     if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                     for statement in node.body for child in ast.walk(statement))
        for node in nodes:
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
                found.add(node.attr)
            elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
                if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
                    found.add(node.slice.value)
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id == "getattr" and len(node.args) > 1:
                    key = node.args[1]
                elif isinstance(node.func, ast.Attribute) and node.func.attr in {"get", "pop", "setdefault"} and node.args:
                    key = node.args[0]
                else:
                    continue
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    found.add(key.value)
    return found


def declared_paths(model: type[BaseModel], prefix: str = "", ancestors=()) -> set[str]:
    """Retain ownership paths when distinct schemas reuse a field name."""
    if model in ancestors:
        return set()
    result = set()
    for name, field in model.model_fields.items():
        path = f"{prefix}.{name}" if prefix else name
        child = _model_of(field.annotation)
        if child is not None:
            result.update(declared_paths(child, path, (*ancestors, model)))
        else:
            result.add(path)
    return result


def yaml_references(root: Path) -> set[str]:
    """Account for declared getattr setting names without treating prose as code."""
    found = set()

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                # Registry setting references are values of these YAML fields.
                if isinstance(key, str) and key.endswith(("_setting", "_settings")):
                    for name in child if isinstance(child, list) else [child]:
                        if isinstance(name, str):
                            found.add(name.rsplit(".", 1)[-1])
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    for path in sorted((root / "YAML").rglob("*.yml")):
        visit(yaml.safe_load(path.read_text()))
    return found


# Run the command-line entry point for this module.
def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default=str(REPO_ROOT / "config.yml"))
    parser.add_argument("--show-defaults", action="store_true")
    parser.add_argument("--show-review", action="store_true", help="List advisory fields and modules for manual review")
    args = parser.parse_args()

    data = yaml.safe_load(Path(args.config).read_text()) or {}
    orphans: list[str] = []
    defaults: list[str] = []
    _walk(data, Settings, "", orphans, defaults)

    modules, reached = runtime_sources()
    references = runtime_references([modules[name] for name in reached]) | yaml_references(REPO_ROOT)
    review = sorted(path for path in declared_paths(Settings) if path.rsplit(".", 1)[-1] not in references)
    unreachable = sorted(name for name in modules if name.startswith("nerdush.") and name not in reached)

    print(f"config:   {args.config}")
    print(f"orphans:  {len(orphans)}")
    for path in orphans:
        print(f"    {path}")
    print(f"review:   {len(review)} fields without a runtime syntax reference (not proof of dead code)")
    print(f"modules:  {len(unreachable)} outside runtime/CLI/YAML import roots (manual review)")
    if args.show_review:
        for path in review:
            print(f"    {path}")
        for name in unreachable:
            print(f"    {name}")
    print(f"defaults: {len(defaults)} keys restate the model default")
    if args.show_defaults:
        for path in defaults:
            print(f"    {path}")

    return 1 if orphans else 0


if __name__ == "__main__":
    raise SystemExit(main())
