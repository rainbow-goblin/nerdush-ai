"""Canonical Stanza model registry for deterministic linguistic routing."""

from __future__ import annotations

STANZA_MODEL_DIR = "/opt/nerdush/nlp/stanza"
STANZA_RESOURCES_VERSION = "1.14.0"
STANZA_LANGUAGE_PACKAGES: dict[str, str] = {
    "en": "default",
    "es": "default",
    "he": "default",
    "pt": "default",
    "ru": "default",
}
STANZA_LANGUAGE_PROCESSORS: dict[str, str] = {
    "en": "tokenize,mwt,pos,lemma,depparse",
    "es": "tokenize,mwt,pos,lemma,depparse",
    "he": "tokenize,mwt,pos,lemma,depparse",
    "pt": "tokenize,mwt,pos,lemma,depparse",
    # The 1.14.0 Russian resources do not publish an MWT model.
    "ru": "tokenize,pos,lemma,depparse",
}
