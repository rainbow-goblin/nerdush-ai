"""Backend-neutral linguistic analysis used by the deterministic NLP router."""

from __future__ import annotations

import logging
import re
import threading
import unicodedata
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Protocol

_HEBREW_DIACRITICS = re.compile(
    r"[\u0591-\u05bd\u05bf\u05c1\u05c2\u05c4\u05c5\u05c7]"
)

# Zero-width and bidirectional formatting characters carry no linguistic content
# in any supported language. Telegram clients running an RTL interface wrap
# outgoing message text in bidi isolates (U+2066..U+2069) and directional marks,
# which the UD tokenizers admit as real tokens. The resulting extra node
# perturbs the dependency tree and prevents reviewed grammar frames from
# matching text that is visually identical to a curated dataset phrase.
# ZWNJ (U+200C) and ZWJ (U+200D) are deliberately retained: they are orthographic
# in scripts the router may support later.
_FORMAT_CONTROLS = re.compile(
    "["
    "\u00ad"              # soft hyphen
    "\u061c"              # Arabic letter mark
    "\u200b"              # zero width space
    "\u200e\u200f"        # LRM / RLM
    "\u202a-\u202e"       # embedding and override controls
    "\u2060-\u2064"       # word joiner and invisible operators
    "\u2066-\u2069"       # directional isolates
    "\ufeff"              # BOM / zero width no-break space
    "]"
)

logger = logging.getLogger(__name__)
_TORCH_THREAD_CONFIG: tuple[int, int] | None = None
_TORCH_THREAD_CONFIG_LOCK = threading.Lock()


def configure_stanza_torch_threads(
    num_threads: int,
    num_interop_threads: int,
) -> None:
    """Configure the process-wide CPU policy before any Stanza pipeline exists."""

    if num_threads < 1 or num_interop_threads < 1:
        raise ValueError("Stanza PyTorch thread counts must be positive")
    requested = (num_threads, num_interop_threads)
    global _TORCH_THREAD_CONFIG
    with _TORCH_THREAD_CONFIG_LOCK:
        if _TORCH_THREAD_CONFIG is not None:
            if _TORCH_THREAD_CONFIG != requested:
                raise RuntimeError(
                    "Stanza PyTorch thread policy is process-global and is already "
                    f"configured as {_TORCH_THREAD_CONFIG}"
                )
            return
        import torch

        try:
            torch.set_num_threads(num_threads)
            torch.set_num_interop_threads(num_interop_threads)
        except RuntimeError as exc:
            raise RuntimeError(
                "Stanza PyTorch thread policy must be configured before "
                "any PyTorch parallel work"
            ) from exc
        _TORCH_THREAD_CONFIG = requested
    logger.info(
        "STANZA_TORCH_THREAD_POLICY num_threads=%s num_interop_threads=%s",
        num_threads,
        num_interop_threads,
    )


def strip_format_controls(text: str) -> str:
    """Remove zero-width and bidirectional controls before linguistic analysis.

    Applied identically on the compilation and runtime paths so a curated
    dataset phrase and the user message that renders identically produce the
    same token sequence.
    """

    return _FORMAT_CONTROLS.sub("", text)


def normalize_hebrew(text: str) -> str:
    """Normalize Hebrew while preserving identifiers, punctuation and spacing."""

    return _HEBREW_DIACRITICS.sub("", unicodedata.normalize("NFC", text))


@dataclass(frozen=True, slots=True)
class AnalyzedToken:
    text: str
    lemma: str
    upos: str
    feats: str = ""
    head: int = 0
    deprel: str = ""
    start: int | None = None
    end: int | None = None
    space_after: bool = True

    # Produce as dict for deterministic request routing.
    def as_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class AnalysisDocument:
    language: str
    text: str
    normalized_text: str
    backend: str
    model: str
    processors: str
    tokens: tuple[AnalyzedToken, ...]

    # Produce token analysis for deterministic request routing.
    def token_analysis(self) -> list[dict[str, object]]:
        return [token.as_dict() for token in self.tokens]


def apply_lemma_overrides(
    tokens: tuple[AnalyzedToken, ...],
    overrides: dict[str, str] | None,
) -> tuple[AnalyzedToken, ...]:
    """Pin lemmas for surface forms the statistical model gets wrong.

    Applied inside the backend so that compilation and runtime resolve the
    same surface form to the same lemma. Keys are lowercased surface forms.
    """

    if not overrides:
        return tokens
    return tuple(
        replace(token, lemma=overrides[token.text.lower()])
        if token.text.lower() in overrides
        else token
        for token in tokens
    )


class LinguisticBackend(Protocol):
    backend_name: str
    model_name: str
    processors: str

    # Produce analyze for deterministic request routing.
    def analyze(self, text: str) -> AnalysisDocument: ...


class StanzaBackend:
    backend_name = "stanza"

    # Initialize StanzaBackend from the supplied settings and collaborators.
    def __init__(
        self,
        language: str,
        *,
        model_dir: str,
        package: str,
        processors: str,
        resources_version: str,
        use_gpu: bool = False,
        lemma_overrides: dict[str, str] | None = None,
        torch_num_threads: int = 4,
        torch_num_interop_threads: int = 1,
    ) -> None:
        if not use_gpu:
            configure_stanza_torch_threads(
                torch_num_threads,
                torch_num_interop_threads,
            )
        import stanza

        self.language = language
        self.lemma_overrides = dict(lemma_overrides or {})
        self.model_name = package
        self.processors = processors
        self.model_dir = str(Path(model_dir))
        self.resources_version = resources_version
        try:
            self._nlp = stanza.Pipeline(
                lang=language,
                dir=self.model_dir,
                package=package,
                processors=processors,
                use_gpu=use_gpu,
                download_method=None,
                resources_version=resources_version,
                logging_level="WARN",
            )
        except Exception as exc:
            raise RuntimeError(
                f"Stanza models are unavailable for {language} in {self.model_dir}"
            ) from exc

    # Produce analyze for deterministic request routing.
    def analyze(self, text: str) -> AnalysisDocument:
        normalized = strip_format_controls(text)
        if self.language == "he":
            normalized = normalize_hebrew(normalized)
        document = self._nlp(normalized)
        analyzed: list[AnalyzedToken] = []
        sentence_offset = 0
        for sentence in document.sentences:
            for token_index, token in enumerate(sentence.tokens):
                words = list(token.words)
                next_start = (
                    sentence.tokens[token_index + 1].start_char
                    if token_index + 1 < len(sentence.tokens)
                    else None
                )
                token_space_after = bool(
                    next_start is not None
                    and token.end_char is not None
                    and any(
                        char.isspace()
                        for char in normalized[token.end_char : next_start]
                    )
                )
                for word_index, word in enumerate(words):
                    lemma = str(word.lemma or "").strip()
                    upos = str(word.upos or "").strip()
                    if (
                        not str(word.text).strip()
                        or lemma in {"", "_"}
                        or upos in {"", "_"}
                    ):
                        raise RuntimeError(
                            f"Stanza returned incomplete annotation for {self.language}"
                        )
                    word_head = int(word.head or 0)
                    analyzed.append(
                        AnalyzedToken(
                            text=str(word.text),
                            lemma=lemma,
                            upos=upos,
                            feats=str(word.feats or ""),
                            head=0 if word_head == 0 else sentence_offset + word_head,
                            deprel=str(word.deprel or ""),
                            start=getattr(word, "start_char", None)
                            if getattr(word, "start_char", None) is not None
                            else token.start_char,
                            end=getattr(word, "end_char", None)
                            if getattr(word, "end_char", None) is not None
                            else token.end_char,
                            space_after=(
                                token_space_after if word_index == len(words) - 1 else False
                            ),
                        )
                    )
            sentence_offset = len(analyzed)
        if normalized.strip() and not analyzed:
            raise RuntimeError(f"Stanza returned no tokens for {self.language}")
        analyzed = list(apply_lemma_overrides(tuple(analyzed), self.lemma_overrides))
        return AnalysisDocument(
            language=self.language,
            text=text,
            normalized_text=normalized,
            backend=self.backend_name,
            model=self.model_name,
            processors=self.processors,
            tokens=tuple(analyzed),
        )
