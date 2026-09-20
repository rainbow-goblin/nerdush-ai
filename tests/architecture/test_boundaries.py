"""Positive and negative fixtures for the static V2 architecture gate."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest

from scripts.check_architecture import check_repository, cycles, main


REPO_ROOT = Path(__file__).resolve().parents[2]


class BoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.policy = {
            "schema_version": 1,
            "source_root": "sources/nerdush",
            "namespace": "nerdush",
            "components": {
                "contracts": {"owner": "Data", "depends_on": [], "external_imports": []},
                "tools": {"owner": "Execution", "depends_on": ["contracts"], "external_imports": []},
                "planning": {"owner": "Pure planner", "depends_on": ["contracts"], "external_imports": []},
                "app": {"owner": "Wiring", "depends_on": ["tools", "planning", "contracts"], "external_imports": []},
            },
        }
        self.write("sources/nerdush/__init__.py", '"""Root."""\n')
        for name in self.policy["components"]:
            self.write(f"sources/nerdush/{name}/__init__.py", '"""Owner."""\n')
        self.save_policy()

    def write(self, path: str, content: str) -> None:
        destination = self.root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(content, encoding="utf-8")

    def save_policy(self) -> None:
        self.write("architecture/v2-boundaries.json", json.dumps(self.policy))

    def codes(self) -> set[str]:
        violations, _ = check_repository(self.root)
        return {violation.code for violation in violations}

    def test_declared_import_and_stdlib_are_allowed(self) -> None:
        self.write("sources/nerdush/tools/service.py", "from nerdush.contracts import Value\nimport json\n")
        self.assertEqual(self.codes(), set())

    def test_forbidden_absolute_import(self) -> None:
        self.write("sources/nerdush/planning/compiler.py", "import nerdush.tools\n")
        self.assertIn("forbidden-import", self.codes())

    def test_forbidden_relative_import(self) -> None:
        self.write("sources/nerdush/planning/compiler.py", "from .. import tools\n")
        self.assertIn("forbidden-import", self.codes())

    def test_type_checking_is_not_a_boundary_exception(self) -> None:
        self.write("sources/nerdush/planning/compiler.py", "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import nerdush.tools\n")
        self.assertIn("forbidden-import", self.codes())

    def test_function_local_import_is_checked(self) -> None:
        self.write("sources/nerdush/planning/compiler.py", "def load():\n    from nerdush import tools\n")
        self.assertIn("forbidden-import", self.codes())

    def test_relative_import_from_nested_package(self) -> None:
        self.write("sources/nerdush/planning/nested/__init__.py", "")
        self.write("sources/nerdush/planning/nested/compiler.py", "from ...tools import Result\n")
        self.assertIn("forbidden-import", self.codes())

    def test_relative_import_cannot_escape_source_root(self) -> None:
        self.write("sources/nerdush/planning/compiler.py", "from .... import sources\n")
        self.assertIn("relative-import", self.codes())

    def test_alias_import_is_checked(self) -> None:
        self.write("sources/nerdush/planning/compiler.py", "import nerdush.tools as data\n")
        self.assertIn("forbidden-import", self.codes())

    def test_old_nerdush_modules_cannot_be_used(self) -> None:
        self.write("sources/nerdush/tools/service.py", "from nerdush.agent.service import AgentService\n")
        self.assertIn("module-missing", self.codes())

    def test_alternative_legacy_root_is_rejected(self) -> None:
        self.write("sources/nerdush/tools/service.py", "from sources.nerdush.agent import service\n")
        self.assertIn("legacy-import", self.codes())

    def test_undeclared_third_party_dependency(self) -> None:
        self.write("sources/nerdush/planning/compiler.py", "import httpx\n")
        self.assertIn("external-import", self.codes())

    def test_third_party_allowlist_is_per_owner(self) -> None:
        self.policy["components"]["tools"]["external_imports"] = ["httpx"]
        self.save_policy()
        self.write("sources/nerdush/tools/service.py", "import httpx\n")
        self.assertEqual(self.codes(), set())
        self.write("sources/nerdush/planning/compiler.py", "import httpx\n")
        self.assertIn("external-import", self.codes())

    def test_dangling_import_fails_without_importing_code(self) -> None:
        self.write("sources/nerdush/tools/service.py", "import nerdush.contracts.absent\nraise RuntimeError('must not run')\n")
        self.assertIn("module-missing", self.codes())

    def test_static_analysis_does_not_execute_application(self) -> None:
        self.write("sources/nerdush/tools/service.py", "raise RuntimeError('must not run')\n")
        self.assertEqual(self.codes(), set())

    def test_all_components_have_an_owner(self) -> None:
        self.write("sources/nerdush/mystery/__init__.py", "")
        self.assertIn("owner-unknown", self.codes())

    def test_flat_modules_are_not_an_ownership_escape(self) -> None:
        self.write("sources/nerdush/service.py", "")
        self.assertIn("owner-unknown", self.codes())

    def test_declared_owner_must_exist(self) -> None:
        self.policy["components"]["missing"] = {"owner": "Missing", "depends_on": [], "external_imports": []}
        self.save_policy()
        self.assertIn("owner-missing", self.codes())

    def test_unknown_dependency_is_invalid_policy(self) -> None:
        self.policy["components"]["tools"]["depends_on"] = ["missing"]
        self.save_policy()
        self.assertEqual(self.codes(), {"policy-invalid"})

    def test_policy_cycle_fails_even_without_source_imports(self) -> None:
        self.policy["components"]["contracts"]["depends_on"] = ["tools"]
        self.save_policy()
        self.assertIn("policy-cycle", self.codes())

    def test_import_cycle_inside_one_component(self) -> None:
        self.write("sources/nerdush/tools/a.py", "from . import b\n")
        self.write("sources/nerdush/tools/b.py", "from . import a\n")
        self.assertIn("import-cycle", self.codes())

    def test_explicit_module_self_import_is_a_cycle(self) -> None:
        self.write("sources/nerdush/tools/a.py", "import nerdush.tools.a\n")
        self.assertIn("import-cycle", self.codes())

    def test_from_module_self_import_is_a_cycle(self) -> None:
        self.write("sources/nerdush/tools/a.py", "from .a import Value\n")
        self.assertIn("import-cycle", self.codes())

    def test_allowed_acyclic_imports_inside_component(self) -> None:
        self.write("sources/nerdush/tools/a.py", "from .b import helper\n")
        self.write("sources/nerdush/tools/b.py", "helper = 1\n")
        self.assertEqual(self.codes(), set())

    def test_schema_version_must_be_supported(self) -> None:
        self.policy["schema_version"] = 99
        self.save_policy()
        self.assertEqual(self.codes(), {"policy-invalid"})

    def test_empty_owner_is_rejected(self) -> None:
        self.policy["components"]["tools"]["owner"] = " "
        self.save_policy()
        self.assertEqual(self.codes(), {"policy-invalid"})

    def test_wildcard_import_is_rejected(self) -> None:
        self.write("sources/nerdush/tools/service.py", "from nerdush.contracts import *\n")
        self.assertIn("wildcard-import", self.codes())

    def test_root_init_cannot_reexport_or_start_application(self) -> None:
        self.write("sources/nerdush/__init__.py", "from . import app\n")
        self.assertIn("root-not-inert", self.codes())

    def test_dynamic_import_common_forms_are_rejected(self) -> None:
        for text in (
            "import importlib as loader\nloader.import_module('nerdush.agent')\n",
            "from importlib import import_module as load\nload('nerdush.agent')\n",
            "loader = __import__\nloader('nerdush.agent')\n",
            "from builtins import __import__ as load\nload('nerdush.agent')\n",
            "exec('import nerdush.agent')\n",
        ):
            with self.subTest(text=text):
                self.write("sources/nerdush/tools/service.py", text)
                self.assertIn("dynamic-loading", self.codes())

    def test_app_can_read_version_but_cannot_discover_or_load_plugins(self) -> None:
        self.write('sources/nerdush/app/readiness.py',
                   'from importlib.metadata import version as installed_version\n')
        self.assertEqual(self.codes(), set())
        for source in ('import importlib.metadata\n',
                       'from importlib.metadata import entry_points\n',
                       'from importlib.metadata import distribution\n',
                       'from importlib import import_module\n'):
            with self.subTest(source=source):
                self.write('sources/nerdush/app/readiness.py', source)
                self.assertIn('dynamic-loading', self.codes())

    def test_path_and_module_table_access_are_rejected(self) -> None:
        for text in (
            "import sys\nsys.path.append('sources')\n",
            "import sys as runtime\nruntime.modules['nerdush'] = None\n",
            "from sys import path as paths\npaths.append('sources')\n",
        ):
            with self.subTest(text=text):
                self.write("sources/nerdush/tools/service.py", text)
                self.assertIn("dynamic-loading", self.codes())

    def test_syntax_errors_are_reported(self) -> None:
        self.write("sources/nerdush/tools/service.py", "def invalid(:\n")
        self.assertIn("syntax-error", self.codes())

    def test_subpackages_must_have_init(self) -> None:
        self.write("sources/nerdush/tools/nested/service.py", "")
        self.assertIn("package-missing", self.codes())

    def test_missing_root_cannot_be_green(self) -> None:
        with tempfile.TemporaryDirectory() as empty:
            errors, count = check_repository(Path(empty))
        self.assertEqual(count, 0)
        self.assertEqual([e.code for e in errors], ["policy-invalid"])

    def test_absent_source_cannot_be_green(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "architecture").mkdir()
            (root / "architecture/v2-boundaries.json").write_text(json.dumps(self.policy))
            errors, count = check_repository(root)
        self.assertEqual(count, 0)
        self.assertEqual([e.code for e in errors], ["source-missing"])

    def test_source_file_symlink_is_rejected(self) -> None:
        self.write("legacy.py", "raise RuntimeError('must not run')\n")
        (self.root / "sources/nerdush/tools/legacy.py").symlink_to(self.root / "legacy.py")
        self.assertIn("source-symlink", self.codes())

    def test_cli_returns_failure_code(self) -> None:
        self.write("sources/nerdush/planning/compiler.py", "import nerdush.tools\n")
        with redirect_stdout(io.StringIO()) as output:
            result = main(["--root", str(self.root)])
        self.assertEqual(result, 1)
        self.assertIn("forbidden-import", output.getvalue())

    def test_cycle_witness_is_reproducible(self) -> None:
        self.assertEqual(cycles({"b": {"a"}, "a": {"b"}}), ["a -> b -> a"])


class RepositoryTests(unittest.TestCase):
    def test_readable_ownership_table_matches_policy(self) -> None:
        policy = json.loads((REPO_ROOT / "architecture/v2-boundaries.json").read_text())
        document = (REPO_ROOT / "docs/architecture.md").read_text()
        for name, spec in policy["components"].items():
            dependencies = ", ".join(f"`{item}`" for item in spec["depends_on"]) or "None"
            self.assertIn(f"| `{name}/` | {spec['owner']} | {dependencies} |", document)

    def test_root_pytest_uses_existing_sources_package_root(self) -> None:
        config = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
        settings = config["tool"]["pytest"]["ini_options"]
        self.assertEqual(settings["testpaths"], ["tests"])
        self.assertEqual(settings["pythonpath"], ["sources", "."])

    def test_current_v2_tree_obeys_policy(self) -> None:
        errors, count = check_repository(REPO_ROOT)
        self.assertEqual(errors, [], "\n".join(map(str, errors)))
        self.assertGreaterEqual(count, 19)

    def test_import_resolves_to_v2_and_has_no_startup_side_effects(self) -> None:
        # -I ignores user/site PYTHONPATH. Only V2 is explicitly added here.
        source = REPO_ROOT / "sources"
        components = json.loads((REPO_ROOT / "architecture/v2-boundaries.json").read_text())["components"]
        imports = "; ".join(f"import nerdush.{name}" for name in components)
        code = (
            "import pathlib, sys; "
            f"sys.path.insert(0, {str(source)!r}); "
            "import nerdush; "
            f"{imports}; "
            f"assert str(pathlib.Path(nerdush.__file__).resolve()) == {str(source / 'nerdush/__init__.py')!r}; "
            "assert not any(n.startswith(('redis', 'telegram', 'stanza', 'torch', 'langchain', 'langgraph')) "
            "for n in sys.modules)"
        )
        result = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
