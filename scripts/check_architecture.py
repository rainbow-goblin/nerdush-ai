"""Check V2 ownership and imports without importing application code.

Run from any directory: python /path/to/repo/scripts/check_architecture.py
This is a static architecture gate, not a Python security sandbox.
"""

from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass
import json
from pathlib import Path
import sys
from typing import Iterable


@dataclass(frozen=True)
class Violation:
    code: str
    path: str
    line: int
    detail: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.code}: {self.detail}"


def cycles(graph: dict[str, set[str]]) -> list[str]:
    """Return deterministic cycle witnesses, including within a component."""

    complete: set[str] = set()
    active: list[str] = []
    found: list[str] = []

    def visit(node: str) -> None:
        if node in active:
            start = active.index(node)
            found.append(" -> ".join((*active[start:], node)))
            return
        if node in complete:
            return
        active.append(node)
        for neighbor in sorted(graph.get(node, ())):
            visit(neighbor)
        active.pop()
        complete.add(node)

    for node in sorted(graph):
        visit(node)
    return found


def load_policy(root: Path) -> dict:
    policy = json.loads((root / "architecture/v2-boundaries.json").read_text())
    if policy.get("schema_version") != 1:
        raise ValueError("unsupported boundary policy schema")
    if policy.get("source_root") != "sources/nerdush":
        raise ValueError("V2 has exactly one source root: sources/nerdush")
    if policy.get("namespace") != "nerdush":
        raise ValueError("V2 package namespace must be nerdush")
    components = policy.get("components")
    if not isinstance(components, dict) or not components:
        raise ValueError("components must be a nonempty mapping")
    for name, spec in components.items():
        if not name.isidentifier() or name.startswith("_"):
            raise ValueError(f"invalid component name: {name}")
        if not isinstance(spec, dict) or not isinstance(spec.get("owner"), str):
            raise ValueError(f"{name}: missing owner")
        if not spec["owner"].strip():
            raise ValueError(f"{name}: empty owner")
        for key in ("depends_on", "external_imports"):
            values = spec.get(key)
            if not isinstance(values, list) or not all(
                isinstance(value, str) and value.isidentifier() for value in values
            ):
                raise ValueError(f"{name}: {key} must list import-root names")
            if len(set(values)) != len(values):
                raise ValueError(f"{name}: duplicate {key}")
        unknown = set(spec["depends_on"]) - components.keys()
        if unknown or name in spec["depends_on"]:
            raise ValueError(f"{name}: unknown or self dependency: {sorted(unknown)}")
    return policy


def _imports(
    tree: ast.AST, module: str, is_package: bool
) -> Iterable[tuple[str, int, str]]:
    """Yield import targets; a from-import's leaf may be a symbol, not a module."""

    package = module if is_package else module.rpartition(".")[0]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, node.lineno, "module"
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = package.split(".")
                if node.level > len(parts):
                    yield "!relative-above-root", node.lineno, "module"
                    continue
                prefix = ".".join(parts[:len(parts) - node.level + 1])
                base = f"{prefix}.{base}" if base else prefix
            yield base, node.lineno, "from-base"
            for alias in node.names:
                yield f"{base}.{alias.name}", node.lineno, "symbol"


def _unsafe_loading(tree: ast.AST) -> Iterable[tuple[int, str]]:
    # Common aliases are covered as well as plain sys.path and __import__.
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                aliases[item.asname or item.name.split(".")[0]] = item.name
        elif isinstance(node, ast.ImportFrom) and not node.level:
            for item in node.names:
                aliases[item.asname or item.name] = f"{node.module}.{item.name}"

    def qualified(node: ast.AST) -> str:
        if isinstance(node, ast.Name):
            return aliases.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            return f"{qualified(node.value)}.{node.attr}"
        return ""

    for node in ast.walk(tree):
        if isinstance(node, (ast.Name, ast.Attribute)):
            name = qualified(node)
            if name in {
                "__import__", "eval", "exec", "builtins.__import__",
                "builtins.eval", "builtins.exec", "sys.path", "sys.modules",
            }:
                yield node.lineno, f"dynamic loading/path manipulation: {name}"


def check_repository(root: Path) -> tuple[list[Violation], int]:
    violations: list[Violation] = []

    def add(code: str, path: str, line: int, detail: str) -> None:
        violations.append(Violation(code, path, line, detail))

    try:
        policy = load_policy(root)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        add("policy-invalid", "architecture/v2-boundaries.json", 1, str(exc))
        return violations, 0

    components = policy["components"]
    for cycle in cycles({k: set(v["depends_on"]) for k, v in components.items()}):
        add("policy-cycle", "architecture/v2-boundaries.json", 1, cycle)

    source = root / policy["source_root"]
    if not source.is_dir():
        add("source-missing", policy["source_root"], 1, "V2 source root missing")
        return violations, 0
    for component in components:
        if not (source / component / "__init__.py").is_file():
            add("owner-missing", policy["source_root"], 1, component)
    if not (source / "__init__.py").is_file():
        add("package-missing", policy["source_root"], 1, "missing __init__.py")

    modules: dict[str, tuple[Path, ast.Module, bool]] = {}
    for path in sorted(source.rglob("*.py")):
        relative = path.relative_to(source)
        display = path.relative_to(root).as_posix()
        if path.is_symlink() or any(p.is_symlink() for p in path.parents if p != root):
            add("source-symlink", display, 1, "source must be explicit, not linked to V1")
            continue
        if relative != Path("__init__.py") and (
            len(relative.parts) < 2 or relative.parts[0] not in components
        ):
            add("owner-unknown", display, 1, "register an owning component first")
            continue
        parent = path.parent
        while parent != source.parent:
            if not (parent / "__init__.py").is_file():
                add("package-missing", display, 1, f"{parent.name}/__init__.py")
            parent = parent.parent
        is_package = path.name == "__init__.py"
        parts = relative.parts[:-1] if is_package else (*relative.parts[:-1], path.stem)
        module = ".".join((policy["namespace"], *parts))
        if module in modules:
            add("module-duplicate", display, 1, module)
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=display)
        except (SyntaxError, UnicodeError) as exc:
            add("syntax-error", display, getattr(exc, "lineno", 1), str(exc))
            continue
        modules[module] = (path, tree, is_package)

    graph: dict[str, set[str]] = {name: set() for name in modules}
    stdlib = set(sys.stdlib_module_names) | set(sys.builtin_module_names)
    for module, (path, tree, is_package) in modules.items():
        display = path.relative_to(root).as_posix()
        if module == policy["namespace"]:
            if any(
                not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)
                     and isinstance(n.value.value, str))
                for n in tree.body
            ):
                add("root-not-inert", display, 1, "root package may contain only a docstring")
            continue
        owner = module.split(".")[1]
        for line, detail in _unsafe_loading(tree):
            add("dynamic-loading", display, line, detail)
        for target, line, kind in _imports(tree, module, is_package):
            may_be_symbol = kind == "symbol"
            if target == "!relative-above-root":
                add("relative-import", display, line, "relative import escapes V2 package")
                continue
            if target.endswith(".*"):
                add("wildcard-import", display, line, target)
                continue
            head = target.split(".")[0]
            # The composition root may read installed distribution versions. Only
            # this function is allowed, not a loader module or entry-point discovery.
            if owner == "app" and ((target == "importlib.metadata" and kind == "from-base")
                    or (target == "importlib.metadata.version" and kind == "symbol")):
                continue
            if head in {"importlib", "pkgutil", "runpy"}:
                add("dynamic-loading", display, line, f"loader import: {target}")
                continue
            if head in {"sources", "nerdush_v1"}:
                add("legacy-import", display, line, target)
                continue
            if head != policy["namespace"]:
                if head not in stdlib and head not in components[owner]["external_imports"]:
                    add("external-import", display, line, f"{owner} has not declared {head}")
                continue
            resolved = target
            if target not in modules and may_be_symbol:
                resolved = target.rpartition(".")[0]
            if resolved == policy["namespace"]:
                # A base 'from nerdush import ...' is checked through each leaf.
                if may_be_symbol:
                    add("module-missing", display, line, target)
                continue
            if resolved not in modules:
                add("module-missing", display, line, target)
                continue
            dependency = resolved.split(".")[1]
            if dependency != owner and dependency not in components[owner]["depends_on"]:
                add("forbidden-import", display, line, f"{owner} -> {dependency}")
            # 'from . import child' also yields its own package as the base.
            # That base is not an explicit self-dependency.
            if resolved != module or kind == "module" or (
                kind == "from-base" and not is_package
            ):
                graph[module].add(resolved)

    for cycle in cycles(graph):
        add("import-cycle", policy["source_root"], 1, cycle)
    unique = sorted(set(violations), key=lambda v: (v.path, v.line, v.code, v.detail))
    return unique, len(modules)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args(argv)
    violations, count = check_repository(args.root.resolve())
    for violation in violations:
        print(violation)
    if violations:
        print(f"Architecture check failed: {len(violations)} violation(s).")
        return 1
    print(f"Architecture check passed: {count} V2 modules; no dependency cycles.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
