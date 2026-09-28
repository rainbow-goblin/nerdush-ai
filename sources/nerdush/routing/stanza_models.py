"""Versioned, persistent provisioning for Stanza routing models."""

from __future__ import annotations

import fcntl
import hashlib
import importlib.metadata
import json
import logging
import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

MANIFEST_SCHEMA = "nerdush-stanza-model-cache/v1"
MANIFEST_FILENAME = "nerdush-model-manifest.json"
LOCK_FILENAME = ".nerdush-models.lock"


@dataclass(frozen=True, slots=True)
class StanzaModelCacheStatus:
    model_dir: str
    fingerprint: str
    refreshed: bool
    reason: str


# Produce stanza model spec for deterministic request routing.
def stanza_model_spec(
    *,
    resources_version: str,
    packages: Mapping[str, str],
    processors: Mapping[str, str],
) -> dict[str, object]:
    return {
        "schema": MANIFEST_SCHEMA,
        "stanza_version": importlib.metadata.version("stanza"),
        "resources_version": resources_version,
        "processors": dict(sorted(processors.items())),
        "packages": dict(sorted(packages.items())),
    }


# Produce stanza model fingerprint for deterministic request routing.
def stanza_model_fingerprint(spec: Mapping[str, object]) -> str:
    encoded = json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


# Read manifest.
def _read_manifest(path: Path) -> dict[str, object] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


# Check cache is complete for deterministic request routing.
def _cache_is_complete(
    model_dir: Path,
    manifest: Mapping[str, object] | None,
    *,
    fingerprint: str,
    languages: set[str],
) -> bool:
    return bool(
        manifest
        and manifest.get("fingerprint") == fingerprint
        and (model_dir / "resources.json").is_file()
        and all((model_dir / language).is_dir() for language in languages)
    )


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


def ensure_stanza_models(
    *,
    model_dir: str,
    resources_version: str,
    packages: Mapping[str, str],
    processors: Mapping[str, str],
    allow_download: bool,
    force: bool = False,
) -> StanzaModelCacheStatus:
    """Ensure one exact Stanza model set, without request-time downloads."""

    directory = Path(model_dir)
    directory.mkdir(parents=True, exist_ok=True)
    spec = stanza_model_spec(
        resources_version=resources_version,
        packages=packages,
        processors=processors,
    )
    fingerprint = stanza_model_fingerprint(spec)
    manifest_path = directory / MANIFEST_FILENAME
    languages = set(packages)

    with _exclusive_lock(directory / LOCK_FILENAME):
        manifest = _read_manifest(manifest_path)
        if not force and _cache_is_complete(
            directory,
            manifest,
            fingerprint=fingerprint,
            languages=languages,
        ):
            logger.info(
                "STANZA_MODEL_CACHE_HIT model_dir=%s fingerprint=%s",
                directory,
                fingerprint,
            )
            return StanzaModelCacheStatus(
                str(directory), fingerprint, False, "manifest_match"
            )

        if not allow_download:
            raise RuntimeError(
                "stanza_model_cache_refresh_required:"
                f"{directory}:{fingerprint}"
            )

        reason = "forced" if force else "manifest_or_files_changed"
        logger.info(
            "STANZA_MODEL_CACHE_REFRESH model_dir=%s fingerprint=%s reason=%s",
            directory,
            fingerprint,
            reason,
        )
        import stanza

        for index, (language, package) in enumerate(sorted(packages.items())):
            stanza.download(
                language,
                model_dir=str(directory),
                package=package,
                processors=processors[language],
                resources_version=resources_version,
                download_json=index == 0,
                verbose=False,
            )

        payload = {
            **spec,
            "fingerprint": fingerprint,
            "prepared_at": datetime.now(UTC).isoformat(),
        }
        temporary = manifest_path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        temporary.replace(manifest_path)
        logger.info(
            "STANZA_MODEL_CACHE_READY model_dir=%s fingerprint=%s",
            directory,
            fingerprint,
        )
        return StanzaModelCacheStatus(str(directory), fingerprint, True, reason)
