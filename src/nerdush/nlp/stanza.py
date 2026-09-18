"""Persistent warmed CPU pipelines, with explicit provisioning outside requests."""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from threading import Lock

from nerdush.contracts.base import digest
from nerdush.contracts.understanding import LinguisticSettings
from .linguistic_backend import StanzaBackend

logger = logging.getLogger(__name__)


class StanzaPool:
    def __init__(self, settings: LinguisticSettings, model_dir: Path):
        self.settings = settings
        self.model_dir = model_dir
        self.languages = tuple(m.language for m in settings.languages)
        self._prepare_lock = Lock()
        self._backends = {}
        self._locks = {}
        self.revision: str | None = None

    @property
    def ready(self) -> bool:
        return self.revision is not None

    def prepare(self) -> None:
        """Call once at startup in a worker thread; never download on this path."""
        with self._prepare_lock:
            if self.ready:
                return
            import stanza
            if stanza.__version__ != self.settings.stanza_version:
                raise RuntimeError("stanza_version_mismatch")
            resources = self.model_dir / "resources.json"
            files = [resources, *sorted(self.model_dir.rglob("*.pt"))]
            if not resources.is_file() or len(files) < 2:
                raise RuntimeError("stanza_models_not_provisioned")
            hashes = []
            for path in files:
                hasher = hashlib.sha256()
                with path.open("rb") as stream:
                    for block in iter(lambda: stream.read(1024 * 1024), b""):
                        hasher.update(block)
                hashes.append((str(path.relative_to(self.model_dir)), hasher.hexdigest()))
            backends = {}
            for spec in self.settings.languages:
                backend = StanzaBackend(spec.language, model_dir=str(self.model_dir), package=spec.package,
                    processors=spec.processors, resources_version=self.settings.resources_version,
                    lemma_overrides={o.surface: o.lemma for o in spec.lemma_overrides},
                    torch_num_threads=self.settings.torch_threads,
                    torch_num_interop_threads=self.settings.torch_interop_threads)
                for phrase in spec.warmup_phrases:
                    backend.analyze(phrase)
                backends[spec.language] = backend
                logger.info("V2_STANZA_LANGUAGE_READY language=%s", spec.language)
            self._backends = backends
            self._locks = {language: Lock() for language in backends}
            self.revision = digest({"settings": self.settings.fingerprint(), "models": hashes,
                                    "adapter": "nerdush-stanza-ud/v1"})
            logger.info("V2_STANZA_READY revision=%s languages=%s", self.revision, ",".join(self.languages))

    def parse(self, language: str, text: str):
        if not self.ready:
            raise RuntimeError("linguistic_backends_not_ready")
        if language not in self._backends:
            raise ValueError("unsupported_language")
        # Stanza pipelines are retained, not rebuilt per request; inference for
        # one language is serialized. Different language pipelines are separate.
        with self._locks[language]:
            return self._backends[language].analyze(text)
