"""Canonical model registry for deterministic linguistic routing."""

from __future__ import annotations

SPACY_LANGUAGE_MODELS: dict[str, str] = {
    "en": "en_core_web_sm",
    "es": "es_core_news_sm",
    "pt": "pt_core_news_sm",
    "ru": "ru_core_news_sm",
}

HEBREW_ANALYSIS_BACKEND = "hebpipe+hebspacy"
HEBREW_MORPHOLOGY_MODEL = "hebpipe-v4"
