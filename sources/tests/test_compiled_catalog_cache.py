from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from nerdush.routing.compiled_catalog import ensure_compiled_catalog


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


def _compiler(calls: list[int]):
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

    def fail(*_args, **_kwargs):
        raise RuntimeError("compile failed")

    with pytest.raises(RuntimeError, match="compile failed"):
        ensure_compiled_catalog(**paths, settings=_settings(), compiler=fail)

    assert paths["output_file"].read_bytes() == previous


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

    def slow_compiler(*args, **kwargs):
        time.sleep(0.05)
        return base_compiler(*args, **kwargs)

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
