"""Deterministic text-language detection restored from the V1 NLP router."""

from __future__ import annotations

import logging
import re

from nerdush.contracts.understanding import LinguisticSettings

logger = logging.getLogger(__name__)

_HEBREW_RE = re.compile(r"[\u0590-\u05ff]")
_CYRILLIC_RE = re.compile(r"[\u0400-\u052f]")


class LanguageDetector:
    """Use script gates for short text, then the seeded V1 detector."""

    def __init__(self, settings: LinguisticSettings, detector=None):
        self._languages = frozenset(item.language for item in settings.languages)
        self._confidence_floor = settings.language_confidence_floor
        self._detector = detector
        self._loaded = detector is not None
        if detector is None:
            self._load()

    def _load(self):
        if self._loaded:
            return self._detector
        self._loaded = True
        try:
            from langdetect import DetectorFactory, detect_langs
            DetectorFactory.seed = 0
            self._detector = detect_langs
        except ImportError as exc:
            logger.error("NLP_LANGUAGE_DETECTOR_UNAVAILABLE error_type=%s",
                         type(exc).__name__)
            raise RuntimeError("language_detector_dependency_unavailable") from None
        return self._detector

    def detect(self, text: str) -> tuple[str, float | None]:
        if _HEBREW_RE.search(text):
            return "he", 1.0
        if _CYRILLIC_RE.search(text):
            return "ru", 1.0
        detector = self._load()
        if detector is not None:
            try:
                candidates = detector(text)
            except Exception as exc:
                logger.debug("NLP_LANGUAGE_DETECTION_FAILED error_type=%s",
                             type(exc).__name__)
            else:
                if candidates:
                    candidate = candidates[0]
                    language = str(getattr(candidate, "lang", "xx")).strip().lower()
                    try:
                        confidence = round(float(getattr(candidate, "prob", None)), 6)
                    except (TypeError, ValueError):
                        confidence = None
                    if (language in self._languages and
                            (confidence is None or confidence >= self._confidence_floor)):
                        return language, confidence
        return ("en", None) if text.strip() else ("xx", None)
