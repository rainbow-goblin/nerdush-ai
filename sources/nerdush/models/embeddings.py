from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from nerdush.config import ConnectionSettings, EmbeddingRouteSettings, ModelDefinition


logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class EmbeddingDescriptor:
    profile_name: str
    provider: str
    model: str
    dimensions: int
    index_version: int
    embedding_space_id: str | None = None

    # Produce identity for model selection and invocation.
    @property
    def identity(self) -> str:
        return f"{self.provider}:{self.model}:{self.dimensions}:v{self.index_version}"

    # Produce index suffix for model selection and invocation.
    @property
    def index_suffix(self) -> str:
        raw = f"{self.provider}_{self.model}_{self.dimensions}_v{self.index_version}"
        return "".join(character if character.isalnum() else "_" for character in raw)


@dataclass(frozen=True, slots=True)
class EmbeddingResult:
    vector: list[float]
    descriptor: EmbeddingDescriptor


class EmbeddingRegistry:
    """Embedding providers with a canonical writer and query-only failover.

    Persistent vectors are always created by the route's primary model. Query
    embeddings may fail over to explicitly compatible models that declare the
    same embedding_space_id and dimensions in configuration.
    """

    # Initialize EmbeddingRegistry from the supplied settings and collaborators.
    def __init__(
        self,
        connections: dict[str, ConnectionSettings],
        models: dict[str, ModelDefinition],
        routing: dict[str, EmbeddingRouteSettings],
        *,
        default_route: str = "incidents",
    ) -> None:
        self.connections = connections
        self.models = models
        self.routing = routing
        self.default_route = default_route

    # Route the requested value.
    def _route(self, route_name: str | None = None) -> EmbeddingRouteSettings:
        name = route_name or self.default_route
        try:
            return self.routing[name]
        except KeyError as exc:
            raise RuntimeError(f"Unknown embedding route: {name}") from exc

    # Produce primary model name for model selection and invocation.
    def _primary_model_name(self, route_name: str | None = None) -> str:
        return self._route(route_name).primary

    # Produce query model names for model selection and invocation.
    def _query_model_names(self, route_name: str | None = None) -> list[str]:
        route = self._route(route_name)
        return [route.primary, *route.query_fallbacks]

    # Produce connection name for model selection and invocation.
    def _connection_name(self, model: ModelDefinition) -> str:
        configured = [
            name
            for name in sorted(
                model.connections,
                key=lambda item: (self.connections[item].priority, item),
            )
            if self._configured(self.connections[name])
        ]
        if not configured:
            raise RuntimeError(f"No configured connection for embedding model {model.model}")
        return configured[0]

    # Produce descriptor for model selection and invocation.
    def descriptor(
        self,
        model_name: str | None = None,
        *,
        route_name: str | None = None,
    ) -> EmbeddingDescriptor:
        name = model_name or self._primary_model_name(route_name)
        model = self.models[name]
        connection = self.connections[self._connection_name(model)]
        return EmbeddingDescriptor(
            profile_name=name,
            provider=connection.driver,
            model=model.model,
            dimensions=int(model.options["dimensions"]),
            index_version=int(model.options.get("index_version", 1)),
            embedding_space_id=model.options.get("embedding_space_id"),
        )

    # Produce model for model selection and invocation.
    @lru_cache(maxsize=None)
    def model(self, model_name: str) -> Any:
        model = self.models[model_name]
        if model.capability != "embedding":
            raise RuntimeError(f"Model {model_name} is not an embedding model")
        connection = self.connections[self._connection_name(model)]
        return self._build(model, connection)

    # Check configured for model selection and invocation.
    @staticmethod
    def _configured(connection: ConnectionSettings) -> bool:
        if connection.driver == "ollama":
            return bool(connection.base_url)
        configured = (
            connection.api_key.get_secret_value() if connection.api_key else None
        )
        key = (
            os.environ.get(connection.api_key_env or "")
            if connection.api_key_env
            else None
        ) or configured
        return bool(key)

    # Produce key for model selection and invocation.
    @staticmethod
    def _key(connection: ConnectionSettings) -> str | None:
        configured = (
            connection.api_key.get_secret_value() if connection.api_key else None
        )
        key = (
            os.environ.get(connection.api_key_env or "")
            if connection.api_key_env
            else None
        ) or configured
        if not key:
            raise RuntimeError(
                f"Embedding connection {connection.driver} requires api_key or "
                f"{connection.api_key_env}"
            )
        return key

    # Build the requested value.
    def _build(
        self,
        model: ModelDefinition,
        connection: ConnectionSettings,
    ) -> Any:
        dimensions = int(model.options["dimensions"])
        metadata_options = {"dimensions", "index_version", "embedding_space_id"}
        extra = {
            key: value
            for key, value in model.options.items()
            if key not in metadata_options
        }
        if connection.driver in {"openai", "fireworks"}:
            from langchain_openai import OpenAIEmbeddings

            return OpenAIEmbeddings(
                model=model.model,
                api_key=self._key(connection),
                base_url=connection.base_url,
                dimensions=dimensions,
                **extra,
            )
        if connection.driver == "ollama":
            from langchain_ollama import OllamaEmbeddings

            return OllamaEmbeddings(
                model=model.model,
                base_url=connection.base_url,
                dimensions=dimensions,
                **extra,
            )
        raise RuntimeError(
            f"Unsupported embedding connection: {connection.driver}"
        )

    # Produce embed result with model for model selection and invocation.
    async def _embed_result_with_model(
        self,
        text: str,
        model_name: str,
    ) -> EmbeddingResult:
        vector = await self.model(model_name).aembed_query(text)
        descriptor = self.descriptor(model_name)
        if len(vector) != descriptor.dimensions:
            raise RuntimeError(
                f"Embedding dimension mismatch for {model_name}: configured "
                f"{descriptor.dimensions}, received {len(vector)}"
            )
        return EmbeddingResult(vector=vector, descriptor=descriptor)

    # Produce embed with model for model selection and invocation.
    async def _embed_with_model(self, text: str, model_name: str) -> list[float]:
        return (await self._embed_result_with_model(text, model_name)).vector

    async def embed_document_result(
        self,
        text: str,
        *,
        route_name: str | None = None,
    ) -> EmbeddingResult:
        """Embed a persistent document using the canonical primary only."""

        return await self._embed_result_with_model(
            text,
            self._primary_model_name(route_name),
        )

    # Produce embed document for model selection and invocation.
    async def embed_document(
        self,
        text: str,
        *,
        route_name: str | None = None,
    ) -> list[float]:
        return (
            await self.embed_document_result(text, route_name=route_name)
        ).vector

    async def embed_query_result(
        self,
        text: str,
        model_name: str | None = None,
        *,
        route_name: str | None = None,
    ) -> EmbeddingResult:
        """Embed a query and report which compatible provider produced it."""

        candidates = [model_name] if model_name else self._query_model_names(route_name)
        failures: list[str] = []
        for candidate in candidates:
            try:
                return await self._embed_result_with_model(text, candidate)
            except Exception as exc:
                failures.append(f"{candidate}: {type(exc).__name__}: {exc}")
                if len(candidates) > 1:
                    logger.warning(
                        "Embedding query failed via %s; trying next compatible provider: %s",
                        candidate,
                        exc,
                    )

        raise RuntimeError(
            "All embedding query candidates failed: " + " | ".join(failures)
        )

    # Produce embed query for model selection and invocation.
    async def embed_query(
        self,
        text: str,
        model_name: str | None = None,
        *,
        route_name: str | None = None,
    ) -> list[float]:
        return (
            await self.embed_query_result(
                text,
                model_name=model_name,
                route_name=route_name,
            )
        ).vector
