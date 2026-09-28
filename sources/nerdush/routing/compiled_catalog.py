"""Versioned persistent cache for compiled deterministic NLP catalogs."""

from __future__ import annotations

import fcntl
import hashlib
import importlib.metadata
import json
import logging
import os
import shutil
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

MANIFEST_SCHEMA = "nerdush-compiled-nlp-cache/v1"
CATALOG_SCHEMA = "nerdush-action-catalog/v2"
GRAMMAR_FRAME_SCHEMA = "nerdush-ud-grammar-frame/v5"
REPORT_SCHEMA = "nerdush-action-compilation-report/v2"
LOCK_FILENAME = ".nerdush-compiled-catalog.lock"
COMPILER_SCHEMA_VERSION = 10

Compiler = Callable[..., dict[str, Any]]


@dataclass(frozen=True, slots=True)
class CompiledCatalogCacheStatus:
    output_file: str
    fingerprint: str
    refreshed: bool
    reason: str


# Produce sha256 for deterministic request routing.
def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


# Read json.
def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None

def _cleanup_orphaned_compilations(parent: Path) -> int:
    """Remove abandoned temporary builds while the catalog lock is held."""

    removed = 0
    for path in parent.glob(".compiled-*"):
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
            removed += int(not path.exists())
    return removed


# Produce source files for deterministic request routing.
def _source_files(
    source_dir: Path,
    actions_dir: Path,
    tool_catalog_file: Path,
) -> dict[str, str]:
    files: list[tuple[str, Path]] = []
    files.extend(
        (f"datasets/{path.relative_to(source_dir).as_posix()}", path)
        for path in source_dir.rglob("*.yml")
    )
    files.extend(
        (f"actions/{path.relative_to(actions_dir).as_posix()}", path)
        for path in actions_dir.glob("*.yml")
    )
    files.append((f"tool-catalog/{tool_catalog_file.name}", tool_catalog_file))
    return {name: _sha256(path) for name, path in sorted(files)}


# Produce compiler files for deterministic request routing.
def _compiler_files() -> dict[str, str]:
    directory = Path(__file__).resolve().parent
    names = (
        "nlp_compile.py",
        "grammar_frames.py",
        "linguistic_backend.py",
        "evidence_topics.py",
    )
    return {name: _sha256(directory / name) for name in names}


def compiled_catalog_spec(
    *,
    source_dir: Path,
    actions_dir: Path,
    tool_catalog_file: Path,
    model_manifest_file: Path,
    settings: object,
) -> dict[str, Any]:
    """Return every input that can change compiled catalog semantics."""

    model_manifest = _read_json(model_manifest_file)
    model_fingerprint = str((model_manifest or {}).get("fingerprint") or "")
    if not model_fingerprint:
        raise RuntimeError(
            f"stanza_model_manifest_unavailable:{model_manifest_file}"
        )
    return {
        "schema": MANIFEST_SCHEMA,
        "compiler_schema_version": COMPILER_SCHEMA_VERSION,
        "grammar_frame_schema": GRAMMAR_FRAME_SCHEMA,
        "stanza_version": importlib.metadata.version("stanza"),
        "stanza_resources_version": str(
            getattr(settings, "stanza_resources_version")
        ),
        "stanza_model_fingerprint": model_fingerprint,
        "stanza_model_packages": dict(
            sorted(getattr(settings, "stanza_model_packages").items())
        ),
        "stanza_processors_by_language": dict(
            sorted(getattr(settings, "stanza_processors_by_language").items())
        ),
        "stanza_use_gpu": bool(getattr(settings, "stanza_use_gpu")),
        "rules_version": str(getattr(settings, "rules_version")),
        "matcher_mode": str(getattr(settings, "matcher_mode")),
        "supported_languages": sorted(getattr(settings, "supported_languages")),
        "source_priorities": dict(
            sorted(getattr(settings, "source_priorities").items())
        ),
        "lemma_overrides": getattr(settings, "lemma_overrides"),
        "emit_compilation_analysis": bool(
            getattr(settings, "emit_compilation_analysis")
        ),
        "sources": _source_files(source_dir, actions_dir, tool_catalog_file),
        "compiler_files": _compiler_files(),
    }


# Produce compiled catalog fingerprint for deterministic request routing.
def compiled_catalog_fingerprint(spec: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        spec,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


# Check catalog is valid for deterministic request routing.
def _catalog_is_valid(path: Path, settings: object) -> bool:
    try:
        payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, yaml.YAMLError):
        return False
    if not isinstance(payload, dict):
        return False
    compiler = payload.get("compiler")
    return bool(
        payload.get("schema") == CATALOG_SCHEMA
        and payload.get("rules_version") == getattr(settings, "rules_version")
        and isinstance(compiler, dict)
        and compiler.get("schema_version") == COMPILER_SCHEMA_VERSION
        and compiler.get("matcher_mode") == getattr(settings, "matcher_mode")
        and compiler.get("grammar_frame_schema") == GRAMMAR_FRAME_SCHEMA
        and isinstance(payload.get("evidence_rules"), list)
        and payload["evidence_rules"]
        and isinstance(payload.get("rules"), list)
        and payload["rules"]
    )


# Check report is valid for deterministic request routing.
def _report_is_valid(path: Path, settings: object) -> bool:
    payload = _read_json(path)
    return bool(
        payload
        and payload.get("schema") == REPORT_SCHEMA
        and payload.get("rules_version") == getattr(settings, "rules_version")
    )


# Produce cache reason for deterministic request routing.
def _cache_reason(
    *,
    output_file: Path,
    report_file: Path,
    manifest: Mapping[str, Any] | None,
    fingerprint: str,
    settings: object,
) -> str | None:
    if not manifest:
        return "manifest_missing_or_invalid"
    if manifest.get("schema") != MANIFEST_SCHEMA:
        return "manifest_schema_changed"
    if manifest.get("fingerprint") != fingerprint:
        return "inputs_changed"
    if not output_file.is_file() or not report_file.is_file():
        return "artifact_missing"
    if manifest.get("catalog_sha256") != _sha256(output_file):
        return "catalog_digest_mismatch"
    if manifest.get("report_sha256") != _sha256(report_file):
        return "report_digest_mismatch"
    if not _catalog_is_valid(output_file, settings):
        return "catalog_validation_failed"
    if not _report_is_valid(report_file, settings):
        return "report_validation_failed"
    return None


# Produce exclusive lock for deterministic request routing.
@contextmanager
def _exclusive_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(descriptor, "r+") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def ensure_compiled_catalog(
    *,
    source_dir: Path,
    actions_dir: Path,
    output_file: Path,
    tool_catalog_file: Path,
    report_file: Path,
    manifest_file: Path,
    model_manifest_file: Path,
    settings: object,
    compiler: Compiler | None = None,
    force: bool = False,
) -> CompiledCatalogCacheStatus:
    """Reuse an exact compiled catalog or atomically rebuild it under a lock."""

    artifact_parents = {
        output_file.parent.resolve(),
        report_file.parent.resolve(),
        manifest_file.parent.resolve(),
    }
    if len(artifact_parents) != 1:
        raise ValueError("compiled_catalog_artifacts_must_share_one_directory")
    output_file.parent.mkdir(parents=True, exist_ok=True)
    report_file.parent.mkdir(parents=True, exist_ok=True)
    manifest_file.parent.mkdir(parents=True, exist_ok=True)
    spec = compiled_catalog_spec(
        source_dir=source_dir,
        actions_dir=actions_dir,
        tool_catalog_file=tool_catalog_file,
        model_manifest_file=model_manifest_file,
        settings=settings,
    )
    fingerprint = compiled_catalog_fingerprint(spec)
    lock_file = manifest_file.parent / LOCK_FILENAME

    with _exclusive_lock(lock_file):
        removed = _cleanup_orphaned_compilations(manifest_file.parent)
        if removed:
            logger.warning("NLP_COMPILED_CATALOG_ORPHANS_REMOVED count=%d", removed)
        manifest = _read_json(manifest_file)
        reason = (
            "forced"
            if force
            else _cache_reason(
                output_file=output_file,
                report_file=report_file,
                manifest=manifest,
                fingerprint=fingerprint,
                settings=settings,
            )
        )
        if reason is None:
            logger.info(
                "NLP_COMPILED_CATALOG_CACHE_HIT path=%s fingerprint=%s",
                output_file,
                fingerprint,
            )
            return CompiledCatalogCacheStatus(
                str(output_file), fingerprint, False, "manifest_match"
            )

        logger.info(
            "NLP_COMPILED_CATALOG_CACHE_MISS path=%s fingerprint=%s reason=%s",
            output_file,
            fingerprint,
            reason,
        )
        if compiler is None:
            from nerdush.routing.nlp_compile import compile_action_catalog

            compiler = compile_action_catalog

        temporary_dir = Path(
            tempfile.mkdtemp(prefix=".compiled-", dir=manifest_file.parent)
        )
        temporary_output = temporary_dir / output_file.name
        temporary_report = temporary_dir / report_file.name
        try:
            compiler(
                source_dir,
                actions_dir,
                temporary_output,
                tool_catalog_file=tool_catalog_file,
                report_file=temporary_report,
                settings=settings,
            )
            if not _catalog_is_valid(temporary_output, settings):
                raise RuntimeError("compiled_catalog_validation_failed")
            if not _report_is_valid(temporary_report, settings):
                raise RuntimeError("compiled_report_validation_failed")
            catalog_sha256 = _sha256(temporary_output)
            report_sha256 = _sha256(temporary_report)
            os.replace(temporary_output, output_file)
            os.replace(temporary_report, report_file)
            manifest_payload = {
                **spec,
                "fingerprint": fingerprint,
                "catalog_sha256": catalog_sha256,
                "report_sha256": report_sha256,
                "compiled_at": datetime.now(UTC).isoformat(),
            }
            temporary_manifest = temporary_dir / manifest_file.name
            temporary_manifest.write_text(
                json.dumps(manifest_payload, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            os.replace(temporary_manifest, manifest_file)
        finally:
            shutil.rmtree(temporary_dir, ignore_errors=True)

        logger.info(
            "NLP_COMPILED_CATALOG_CACHE_READY path=%s fingerprint=%s reason=%s",
            output_file,
            fingerprint,
            reason,
        )
        return CompiledCatalogCacheStatus(
            str(output_file), fingerprint, True, reason
        )
