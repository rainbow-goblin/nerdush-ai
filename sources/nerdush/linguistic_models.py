"""Canonical Stanza model registry for deterministic linguistic routing."""

from __future__ import annotations

STANZA_MODEL_DIR = "/opt/nerdush/nlp/stanza"
STANZA_RESOURCES_VERSION = "1.14.0"
STANZA_PROCESSORS = "tokenize,mwt,pos,lemma,depparse"
STANZA_LANGUAGE_PACKAGES: dict[str, str] = {
    "en": "default",
    "es": "default",
    "he": "default",
    "pt": "default",
    "ru": "default",
}
