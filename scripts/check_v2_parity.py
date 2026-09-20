"""Validate behavioral traceability and the production deployment contract."""

import ast
import json
from pathlib import Path

from nerdush.app.configuration import read_configuration


def _available_tests(root):
    available = set()
    for path in (root / "tests").rglob("test_*.py"):
        module = ".".join(path.relative_to(root).with_suffix("").parts)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ClassDef):
                available.update(
                    module + "." + node.name + "." + child.name
                    for child in node.body
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and child.name.startswith("test_")
                )
    return available


def _behavioral_parity(root):
    value = json.loads(
        (root / "architecture/v2-parity-matrix.json").read_text(encoding="utf-8")
    )
    if value["schema_id"] != "nerdush.parity-matrix/v1":
        raise ValueError("unsupported_parity_matrix")
    rows = value["scenarios"]
    if [row["id"] for row in rows] != [
        "G" + str(number).zfill(2) for number in range(1, 36)
    ]:
        raise ValueError("golden_scenarios_missing_or_duplicated")
    extensions = value.get("extensions", [])
    if [row["id"] for row in extensions] != [
        "R" + str(number).zfill(2) for number in range(1, 9)
    ]:
        raise ValueError("replacement_areas_missing_or_duplicated")
    available = _available_tests(root)
    referenced = set()
    for row in (*rows, *extensions):
        if not row["test_ids"] or not set(row["test_ids"]) <= available:
            raise ValueError("golden_test_reference_missing:" + row["id"])
        referenced.update(row["test_ids"])
    if not (root / value["real_language_gate"]).is_file():
        raise ValueError("mandatory_real_language_gate_missing")
    return len(rows), len(extensions), len(referenced)


def _deployment_parity(root):
    configured = read_configuration(root / "sources/config.yml").values
    if configured["runtime"] != {
        "state_directory": "/opt/nerdush/state",
        "compiled_directory": "/opt/nerdush/nlp/compiled",
        "model_directory": "/opt/nerdush/nlp/stanza",
        "static_catalog_file": "/opt/nerdush/bot/code/resources/infra-nlp.json",
    }:
        raise ValueError("production_paths_changed")
    if [configured["redis"][name] for name in (
        "runtime_db", "session_db", "memory_db", "vector_db", "checkpoint_db"
    )] != [1, 2, 3, 0, 0]:
        raise ValueError("redis_database_contract_changed")
    for obsolete in ("config/v2", "deploy/v2", "Dockerfile.v2"):
        if (root / obsolete).exists():
            raise ValueError("obsolete_v2_deployment_surface:" + obsolete)

    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    if "COPY src " in dockerfile or "COPY sources" in dockerfile:
        raise ValueError("application_code_baked_into_image")
    compose = (root / "deploy/docker-compose.yml.j2").read_text(encoding="utf-8")
    required = (
        'context: "{{ nerdush_build_context }}"',
        "{{ nerdush_dir }}:{{ nerdush_dir }}",
        "PYTHONPATH: \"{{ nerdush_code_dir }}/sources\"",
        "/opt/redis-stack-data:/data",
    )
    if any(text not in compose for text in required) or "network_mode: host" in compose:
        raise ValueError("compose_production_contract_changed")


def main():
    root = Path(__file__).resolve().parents[1]
    rows, extensions, referenced = _behavioral_parity(root)
    _deployment_parity(root)
    print(
        "Parity checks passed: "
        f"{rows} scenarios, {extensions} replacement areas, "
        f"{referenced} referenced tests, production layout unchanged."
    )


if __name__ == "__main__":
    main()
