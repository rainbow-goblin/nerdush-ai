"""Backend-neutral linguistic analysis used by the deterministic NLP router."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Protocol

_HEBREW_DIACRITICS = re.compile(
    r"[\u0591-\u05bd\u05bf\u05c1\u05c2\u05c4\u05c5\u05c7]"
)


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

    def token_analysis(self) -> list[dict[str, object]]:
        return [token.as_dict() for token in self.tokens]


def apply_lemma_overrides(
    tokens: tuple["AnalyzedToken", ...],
    overrides: dict[str, str] | None,
) -> tuple["AnalyzedToken", ...]:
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

    def analyze(self, text: str) -> AnalysisDocument: ...


class SpacyBackend:
    backend_name = "spacy"

    def __init__(
        self,
        language: str,
        model_name: str,
        *,
        lemma_overrides: dict[str, str] | None = None,
    ) -> None:
        import spacy

        self.language = language
        self.model_name = model_name
        self.lemma_overrides = dict(lemma_overrides or {})
        self.processors = "tokenize,lemma,pos,morph,depparse"
        try:
            self._nlp = spacy.load(model_name)
        except Exception as exc:
            raise RuntimeError(
                f"Full SpaCy model is unavailable for {language}: {model_name}"
            ) from exc

    @property
    def model_version(self) -> str:
        return str(getattr(self._nlp, "meta", {}).get("version", ""))

    def analyze(self, text: str) -> AnalysisDocument:
        document = self._nlp(text)
        tokens = tuple(
            AnalyzedToken(
                text=token.text,
                lemma=token.lemma_,
                upos=token.pos_,
                feats=str(token.morph),
                head=0 if token.dep_ == "ROOT" else token.head.i + 1,
                deprel=token.dep_,
                start=token.idx,
                end=token.idx + len(token.text),
                space_after=bool(token.whitespace_),
            )
            for token in document
        )
        tokens = apply_lemma_overrides(tokens, self.lemma_overrides)
        return AnalysisDocument(
            language=self.language,
            text=text,
            normalized_text=text,
            backend=self.backend_name,
            model=self.model_name,
            processors=self.processors,
            tokens=tokens,
        )


class StanzaHebrewBackend:
    backend_name = "stanza"

    def __init__(
        self,
        *,
        model_dir: str,
        package: str,
        processors: str,
        use_gpu: bool = False,
        lemma_overrides: dict[str, str] | None = None,
    ) -> None:
        import stanza

        self.lemma_overrides = dict(lemma_overrides or {})
        self.model_name = package
        self.processors = processors
        self.model_dir = str(Path(model_dir))
        try:
            self._nlp = stanza.Pipeline(
                lang="he",
                dir=self.model_dir,
                package=package,
                processors=processors,
                use_gpu=use_gpu,
                download_method=None,
                logging_level="WARN",
            )
        except Exception as exc:
            raise RuntimeError(
                "Hebrew Stanza models are unavailable; rebuild the container image"
            ) from exc

    def analyze(self, text: str) -> AnalysisDocument:
        normalized = normalize_hebrew(text)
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
                            "Hebrew Stanza returned an incomplete linguistic annotation"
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
            raise RuntimeError("Hebrew Stanza returned no tokens")
        analyzed = list(apply_lemma_overrides(tuple(analyzed), self.lemma_overrides))
        return AnalysisDocument(
            language="he",
            text=text,
            normalized_text=normalized,
            backend=self.backend_name,
            model=self.model_name,
            processors=self.processors,
            tokens=tuple(analyzed),
        )
