from __future__ import annotations

import asyncio

from nerdush.config import ConnectionSettings, EmbeddingRouteSettings, ModelDefinition
from nerdush.models.embeddings import EmbeddingRegistry


class FakeEmbeddings:
    # Initialize FakeEmbeddings from the supplied settings and collaborators.
    def __init__(self, vector: list[float]):
        self.vector = vector
        self.calls = 0

    # Set up the test scenario for aembed query.
    async def aembed_query(self, _text: str) -> list[float]:
        self.calls += 1
        return self.vector


# Set up the test scenario for registry.
def _registry() -> EmbeddingRegistry:
    connections = {
        "fireworks_primary": ConnectionSettings(
            driver="fireworks",
            priority=10,
            base_url="https://api.fireworks.ai/inference/v1",
            api_key="test-key",
        )
    }
    models = {
        "cloud": ModelDefinition(
            capability="embedding",
            model="fireworks/qwen3-embedding-8b",
            connections=["fireworks_primary"],
            options={
                "dimensions": 3,
                "index_version": 2,
                "embedding_space_id": "qwen-test-space",
            },
        )
    }
    routes = {"incidents": EmbeddingRouteSettings(primary="cloud")}
    return EmbeddingRegistry(connections, models, routes)


# Regression case: fireworks is canonical writer and query provider.
def test_fireworks_is_canonical_writer_and_query_provider(monkeypatch) -> None:
    registry = _registry()
    cloud = FakeEmbeddings([0.1, 0.2, 0.3])
    monkeypatch.setattr(registry, "model", lambda _name: cloud)

    assert asyncio.run(registry.embed_document("incident")) == [0.1, 0.2, 0.3]
    assert asyncio.run(registry.embed_query("incident")) == [0.1, 0.2, 0.3]
    assert cloud.calls == 2


# Regression case: descriptor is fireworks.
def test_descriptor_is_fireworks() -> None:
    descriptor = _registry().descriptor()
    assert descriptor.profile_name == "cloud"
    assert descriptor.provider == "fireworks"
    assert descriptor.model == "fireworks/qwen3-embedding-8b"
    assert descriptor.dimensions == 3
    assert descriptor.index_version == 2


# Regression case: registry retains generic ollama embedding support.
def test_registry_retains_generic_ollama_embedding_support(monkeypatch) -> None:
    connection = ConnectionSettings(
        driver="ollama",
        priority=10,
        base_url="http://192.168.10.111:11434",
    )
    model = ModelDefinition(
        capability="embedding",
        model="nomic-embed-text",
        connections=["ollama_local"],
        options={
            "dimensions": 1024,
            "index_version": 3,
            "embedding_space_id": "nomic-embed-text-1024",
        },
    )
    registry = EmbeddingRegistry(
        {"ollama_local": connection},
        {"local": model},
        {"incidents": EmbeddingRouteSettings(primary="local")},
    )
    captured = {}

    class FakeOllamaEmbeddings:
        # Initialize FakeOllamaEmbeddings from the supplied settings and collaborators.
        def __init__(self, **kwargs):
            captured.update(kwargs)

    import sys
    from types import ModuleType

    module = ModuleType("langchain_ollama")
    module.OllamaEmbeddings = FakeOllamaEmbeddings
    monkeypatch.setitem(sys.modules, "langchain_ollama", module)

    registry.model("local")
    descriptor = registry.descriptor("local")

    assert captured["model"] == "nomic-embed-text"
    assert captured["base_url"] == "http://192.168.10.111:11434"
    assert captured["dimensions"] == 1024
    assert descriptor.provider == "ollama"
    assert descriptor.embedding_space_id == "nomic-embed-text-1024"
    assert descriptor.index_version == 3
