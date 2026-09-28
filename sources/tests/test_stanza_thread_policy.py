from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from nerdush.routing import linguistic_backend


# Regression case: configure stanza torch threads is idempotent for one policy.
def test_configure_stanza_torch_threads_is_idempotent_for_one_policy(
    monkeypatch,
) -> None:
    calls: list[tuple[str, int]] = []
    fake_torch = SimpleNamespace(
        set_num_threads=lambda value: calls.append(("threads", value)),
        set_num_interop_threads=lambda value: calls.append(("interop", value)),
    )
    monkeypatch.setattr(linguistic_backend, "_TORCH_THREAD_CONFIG", None)
    monkeypatch.setitem(sys.modules, "torch", fake_torch)

    linguistic_backend.configure_stanza_torch_threads(4, 1)
    linguistic_backend.configure_stanza_torch_threads(4, 1)

    assert calls == [("threads", 4), ("interop", 1)]


# Regression case: configure stanza torch threads rejects conflicting process policy.
def test_configure_stanza_torch_threads_rejects_conflicting_process_policy(
    monkeypatch,
) -> None:
    fake_torch = SimpleNamespace(
        set_num_threads=lambda _value: None,
        set_num_interop_threads=lambda _value: None,
    )
    monkeypatch.setattr(linguistic_backend, "_TORCH_THREAD_CONFIG", None)
    monkeypatch.setitem(sys.modules, "torch", fake_torch)

    linguistic_backend.configure_stanza_torch_threads(4, 1)

    with pytest.raises(RuntimeError, match="process-global"):
        linguistic_backend.configure_stanza_torch_threads(2, 1)


# Regression case: stanza backend configures cpu threads before pipeline.
def test_stanza_backend_configures_cpu_threads_before_pipeline(
    monkeypatch,
) -> None:
    calls: list[str] = []

    # Configure the requested value.
    def configure(num_threads: int, num_interop_threads: int) -> None:
        assert (num_threads, num_interop_threads) == (4, 1)
        calls.append("threads")

    # Set up the test scenario for pipeline.
    def pipeline(**_kwargs: object) -> object:
        calls.append("pipeline")
        return object()

    monkeypatch.setattr(
        linguistic_backend,
        "configure_stanza_torch_threads",
        configure,
    )
    monkeypatch.setitem(sys.modules, "stanza", SimpleNamespace(Pipeline=pipeline))

    linguistic_backend.StanzaBackend(
        "en",
        model_dir="/tmp/stanza",
        package="default",
        processors="tokenize,pos,lemma,depparse",
        resources_version="1.14.0",
        torch_num_threads=4,
        torch_num_interop_threads=1,
    )

    assert calls == ["threads", "pipeline"]
