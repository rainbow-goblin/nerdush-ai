from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from nerdush.config import load_nlp_routing_settings
from nerdush.routing.compiled_catalog import ensure_compiled_catalog


# Set up the test scenario for settings.
def _settings() -> SimpleNamespace:
    return SimpleNamespace(
        stanza_resources_version="1.14.0",
        stanza_model_packages={"en": "default", "ru": "default"},
        stanza_processors_by_language={
            "en": "tokenize,mwt,pos,lemma,depparse",
            "ru": "tokenize,pos,lemma,depparse",
        },
        stanza_use_gpu=False,
        rules_version="v2",
        matcher_mode="grammar_v5",
        supported_languages={"en", "ru"},
        source_priorities={"manual": 1000},
        lemma_overrides={},
        emit_compilation_analysis=False,
    )


# Set up the test scenario for inputs.
def _inputs(tmp_path: Path) -> dict[str, Path]:
    datasets = tmp_path / "datasets"
    actions = tmp_path / "actions"
    datasets.mkdir()
    actions.mkdir()
    (datasets / "sample.yml").write_text("phrase: status\n", encoding="utf-8")
    (actions / "sample.yml").write_text("action: status\n", encoding="utf-8")
    tool_catalog = tmp_path / "tool-catalog.yml"
    tool_catalog.write_text("tools: []\n", encoding="utf-8")
    model_manifest = tmp_path / "stanza-manifest.json"
    model_manifest.write_text(
        json.dumps({"fingerprint": "models-v1"}), encoding="utf-8"
    )
    compiled = tmp_path / "compiled" / "actions.v5.yml"
    report = tmp_path / "compiled" / "compilation-report.v5.json"
    manifest = tmp_path / "compiled" / "compilation-manifest.v5.json"
    return {
        "source_dir": datasets,
        "actions_dir": actions,
        "tool_catalog_file": tool_catalog,
        "model_manifest_file": model_manifest,
        "output_file": compiled,
        "report_file": report,
        "manifest_file": manifest,
    }


# Set up the test scenario for compiler.
def _compiler(calls: list[int]):
    # Set up the test scenario for compile catalog.
    def compile_catalog(
        _source_dir: Path,
        _actions_dir: Path,
        output_file: Path,
        *,
        tool_catalog_file: Path,
        report_file: Path,
        settings: object,
    ) -> dict:
        assert tool_catalog_file.is_file()
        calls.append(1)
        payload = {
            "schema": "nerdush-action-catalog/v2",
            "rules_version": settings.rules_version,
            "compiler": {
                "schema_version": 10,
                "matcher_mode": "grammar_v5",
                "grammar_frame_schema": "nerdush-ud-grammar-frame/v5",
            },
            "evidence_rules": [{"rule_id": "evidence:sample:en:1"}],
            "rules": [{"rule_id": "sample:en:1"}],
        }
        output_file.parent.mkdir(parents=True, exist_ok=True)
        output_file.write_text(yaml.safe_dump(payload), encoding="utf-8")
        report_file.write_text(
            json.dumps(
                {
                    "schema": "nerdush-action-compilation-report/v2",
                    "rules_version": settings.rules_version,
                }
            ),
            encoding="utf-8",
        )
        return payload

    return compile_catalog


# Regression case: compiled catalog is reused when every input matches.
@pytest.mark.parametrize("use_shipped_settings", [True, False])
def test_configured_compilation_starts_and_reuses_runtime_artifacts(
    tmp_path: Path, monkeypatch, use_shipped_settings: bool
) -> None:
    """Exercise the compiler with resolved configuration, including its defaults."""
    monkeypatch.setattr(
        "nerdush.routing.compiled_catalog.importlib.metadata.version",
        lambda _package: "1.14.0",
    )
    paths = _inputs(tmp_path)
    source_root = Path(__file__).resolve().parents[1]
    shipped = yaml.safe_load((source_root / "config.yml").read_text())
    config = {"paths": {"base_dir": str(tmp_path / "runtime")}}
    if use_shipped_settings:
        config["agent"] = {"nlp_routing": shipped["agent"]["nlp_routing"]}
    config_file = tmp_path / "config.yml"
    config_file.write_text(yaml.safe_dump(config))
    settings = load_nlp_routing_settings(config_file)
    paths.update(
        source_dir=source_root / settings.datasets_dir,
        actions_dir=source_root / settings.actions_dir,
        tool_catalog_file=source_root / settings.tool_catalog_file,
        output_file=Path(settings.selected_compiled_rules_file),
        report_file=Path(settings.selected_compilation_report_file),
        manifest_file=Path(settings.selected_compilation_manifest_file),
    )
    calls: list[int] = []
    compiler = _compiler(calls)
    first = ensure_compiled_catalog(**paths, settings=settings, compiler=compiler)
    second = ensure_compiled_catalog(**paths, settings=settings, compiler=compiler)

    assert first.refreshed is True
    assert second.refreshed is False
    assert calls == [1]
    for field in ("output_file", "report_file", "manifest_file"):
        assert paths[field].parent == tmp_path / "runtime/nlp/compiled"
        assert paths[field].is_file()


# Regression case: compiled catalog is reused when every input matches.
def test_compiled_catalog_is_reused_when_every_input_matches(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "nerdush.routing.compiled_catalog.importlib.metadata.version",
        lambda _package: "1.14.0",
    )
    paths = _inputs(tmp_path)
    calls: list[int] = []

    first = ensure_compiled_catalog(
        **paths, settings=_settings(), compiler=_compiler(calls)
    )
    second = ensure_compiled_catalog(
        **paths, settings=_settings(), compiler=_compiler(calls)
    )

    assert first.refreshed is True
    assert second.refreshed is False
    assert second.reason == "manifest_match"
    assert len(calls) == 1

    forced = ensure_compiled_catalog(
        **paths,
        settings=_settings(),
        compiler=_compiler(calls),
        force=True,
    )
    assert forced.refreshed is True
    assert forced.reason == "forced"
    assert len(calls) == 2


# Regression case: compiled catalog rebuilds when an input or artifact changes.
@pytest.mark.parametrize("change", ["dataset", "models", "corrupt"])
def test_compiled_catalog_rebuilds_when_an_input_or_artifact_changes(
    tmp_path: Path, monkeypatch, change: str
) -> None:
    monkeypatch.setattr(
        "nerdush.routing.compiled_catalog.importlib.metadata.version",
        lambda _package: "1.14.0",
    )
    paths = _inputs(tmp_path)
    calls: list[int] = []
    ensure_compiled_catalog(
        **paths, settings=_settings(), compiler=_compiler(calls)
    )
    if change == "dataset":
        (paths["source_dir"] / "sample.yml").write_text(
            "phrase: health\n", encoding="utf-8"
        )
    elif change == "models":
        paths["model_manifest_file"].write_text(
            json.dumps({"fingerprint": "models-v2"}), encoding="utf-8"
        )
    else:
        paths["output_file"].write_text("corrupted", encoding="utf-8")

    result = ensure_compiled_catalog(
        **paths, settings=_settings(), compiler=_compiler(calls)
    )

    assert result.refreshed is True
    assert len(calls) == 2


# Regression case: failed recompile preserves previous catalog.
def test_failed_recompile_preserves_previous_catalog(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "nerdush.routing.compiled_catalog.importlib.metadata.version",
        lambda _package: "1.14.0",
    )
    paths = _inputs(tmp_path)
    calls: list[int] = []
    ensure_compiled_catalog(
        **paths, settings=_settings(), compiler=_compiler(calls)
    )
    previous = paths["output_file"].read_bytes()
    (paths["source_dir"] / "sample.yml").write_text(
        "phrase: changed\n", encoding="utf-8"
    )

    # Set up the test scenario for fail.
    def fail(*_args, **_kwargs):
        raise RuntimeError("compile failed")

    with pytest.raises(RuntimeError, match="compile failed"):
        ensure_compiled_catalog(**paths, settings=_settings(), compiler=fail)

    assert paths["output_file"].read_bytes() == previous


# Regression case: compiled catalog lock prevents duplicate concurrent compilation.
def test_compiled_catalog_lock_prevents_duplicate_concurrent_compilation(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "nerdush.routing.compiled_catalog.importlib.metadata.version",
        lambda _package: "1.14.0",
    )
    paths = _inputs(tmp_path)
    calls: list[int] = []
    base_compiler = _compiler(calls)

    # Set up the test scenario for slow compiler.
    def slow_compiler(*args, **kwargs):
        time.sleep(0.05)
        return base_compiler(*args, **kwargs)

    # Ensure the requested value.
    def ensure():
        return ensure_compiled_catalog(
            **paths,
            settings=_settings(),
            compiler=slow_compiler,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        statuses = list(executor.map(lambda _item: ensure(), range(2)))

    assert len(calls) == 1
    assert sorted(status.refreshed for status in statuses) == [False, True]


# Regression case: compiled catalog removes abandoned temporary builds.
def test_compiled_catalog_removes_abandoned_temporary_builds(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "nerdush.routing.compiled_catalog.importlib.metadata.version",
        lambda _package: "1.14.0",
    )
    paths = _inputs(tmp_path)
    orphan = paths["output_file"].parent / ".compiled-abandoned"
    orphan.mkdir(parents=True)
    (orphan / "partial.yml").write_text("incomplete", encoding="utf-8")

    ensure_compiled_catalog(
        **paths, settings=_settings(), compiler=_compiler([])
    )

    assert not orphan.exists()
