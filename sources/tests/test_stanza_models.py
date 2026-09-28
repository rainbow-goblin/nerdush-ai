from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from nerdush.routing.linguistic_backend import StanzaBackend
from nerdush.routing.stanza_models import (
    MANIFEST_FILENAME,
    ensure_stanza_models,
)


# Provide a test double for download.
def _fake_download(calls: list[dict], model_dir: Path):
    # Set up the test scenario for download.
    def download(language: str, **kwargs) -> None:
        calls.append({"language": language, **kwargs})
        model_dir.mkdir(parents=True, exist_ok=True)
        (model_dir / "resources.json").write_text("{}", encoding="utf-8")
        (model_dir / language).mkdir(exist_ok=True)

    return download


# Regression case: stanza cache skips download when exact manifest matches.
def test_stanza_cache_skips_download_when_exact_manifest_matches(
    tmp_path: Path, monkeypatch
) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(
        "nerdush.routing.stanza_models.importlib.metadata.version",
        lambda _name: "1.14.0",
    )
    monkeypatch.setitem(
        sys.modules,
        "stanza",
        SimpleNamespace(download=_fake_download(calls, tmp_path)),
    )
    arguments = {
        "model_dir": str(tmp_path),
        "resources_version": "1.14.0",
        "packages": {"en": "default", "ru": "default"},
        "processors": {
            "en": "tokenize,mwt,pos,lemma,depparse",
            "ru": "tokenize,pos,lemma,depparse",
        },
        "allow_download": True,
    }

    first = ensure_stanza_models(**arguments)
    monkeypatch.delitem(sys.modules, "stanza")
    second = ensure_stanza_models(**arguments)

    assert first.refreshed is True
    assert second.refreshed is False
    assert [item["language"] for item in calls] == ["en", "ru"]
    manifest = json.loads((tmp_path / MANIFEST_FILENAME).read_text())
    assert manifest["fingerprint"] == first.fingerprint == second.fingerprint
    assert calls[0]["download_json"] is True
    assert calls[1]["download_json"] is False
    assert calls[0]["processors"] == "tokenize,mwt,pos,lemma,depparse"
    assert calls[1]["processors"] == "tokenize,pos,lemma,depparse"


# Regression case: stanza cache refreshes when resources version changes.
def test_stanza_cache_refreshes_when_resources_version_changes(
    tmp_path: Path, monkeypatch
) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(
        "nerdush.routing.stanza_models.importlib.metadata.version",
        lambda _name: "1.14.0",
    )
    monkeypatch.setitem(
        sys.modules,
        "stanza",
        SimpleNamespace(download=_fake_download(calls, tmp_path)),
    )
    common = {
        "model_dir": str(tmp_path),
        "packages": {"en": "default"},
        "processors": {"en": "tokenize,mwt,pos,lemma,depparse"},
        "allow_download": True,
    }

    old = ensure_stanza_models(resources_version="1.13.0", **common)
    new = ensure_stanza_models(resources_version="1.14.0", **common)

    assert old.fingerprint != new.fingerprint
    assert len(calls) == 2


# Regression case: stanza cache refreshes when processor profile changes.
def test_stanza_cache_refreshes_when_processor_profile_changes(
    tmp_path: Path, monkeypatch
) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(
        "nerdush.routing.stanza_models.importlib.metadata.version",
        lambda _name: "1.14.0",
    )
    monkeypatch.setitem(
        sys.modules,
        "stanza",
        SimpleNamespace(download=_fake_download(calls, tmp_path)),
    )
    common = {
        "model_dir": str(tmp_path),
        "resources_version": "1.14.0",
        "packages": {"ru": "default"},
        "allow_download": True,
    }

    old = ensure_stanza_models(
        processors={"ru": "tokenize,mwt,pos,lemma,depparse"}, **common
    )
    new = ensure_stanza_models(
        processors={"ru": "tokenize,pos,lemma,depparse"}, **common
    )

    assert old.fingerprint != new.fingerprint
    assert len(calls) == 2


# Regression case: stanza cache fails closed when refresh is disabled.
def test_stanza_cache_fails_closed_when_refresh_is_disabled(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "nerdush.routing.stanza_models.importlib.metadata.version",
        lambda _name: "1.14.0",
    )

    with pytest.raises(RuntimeError, match="stanza_model_cache_refresh_required"):
        ensure_stanza_models(
            model_dir=str(tmp_path),
            resources_version="1.14.0",
            packages={"en": "default"},
            processors={"en": "tokenize,mwt,pos,lemma,depparse"},
            allow_download=False,
        )


# Regression case: generic stanza backend preserves ud heads across sentences.
def test_generic_stanza_backend_preserves_ud_heads_across_sentences(
    tmp_path: Path, monkeypatch
) -> None:
    # Set up the test scenario for word.
    def word(text: str, head: int, relation: str):
        return SimpleNamespace(
            text=text,
            lemma=text.casefold(),
            upos="NOUN" if head else "VERB",
            feats="",
            head=head,
            deprel=relation,
            start_char=None,
            end_char=None,
        )

    # Set up the test scenario for token.
    def token(item, start: int, end: int):
        return SimpleNamespace(
            words=[item], start_char=start, end_char=end
        )

    document = SimpleNamespace(
        sentences=[
            SimpleNamespace(
                tokens=[token(word("Show", 0, "root"), 0, 4)]
            ),
            SimpleNamespace(
                tokens=[
                    token(word("Check", 0, "root"), 5, 10),
                    token(word("host", 1, "obj"), 11, 15),
                ]
            ),
        ]
    )
    # Provide a test double for pipeline.
    def fake_pipeline(**_kwargs):
        return lambda _text: document
    monkeypatch.setitem(
        sys.modules, "stanza", SimpleNamespace(Pipeline=fake_pipeline)
    )

    backend = StanzaBackend(
        "en",
        model_dir=str(tmp_path),
        package="default",
        processors="tokenize,mwt,pos,lemma,depparse",
        resources_version="1.14.0",
    )
    analysis = backend.analyze("Show Check host")

    assert [item.head for item in analysis.tokens] == [0, 0, 2]
    assert analysis.language == "en"
