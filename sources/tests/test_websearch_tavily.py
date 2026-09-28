"""Tests for TavilySearchService: no real network call, no real API key."""

from __future__ import annotations

import asyncio
import json
import os

import httpx
import pytest

from nerdush.config import TavilySettings
from nerdush.websearch.tavily import (
    TavilyConfigurationError,
    TavilySearchError,
    TavilySearchService,
)


# Set up the test scenario for service.
def _service(handler, *, settings: TavilySettings | None = None) -> TavilySearchService:
    settings = settings or TavilySettings()
    client = httpx.AsyncClient(base_url=settings.base_url, transport=httpx.MockTransport(handler))
    return TavilySearchService(settings, client=client)


# Regression case: search sends the key and query and never requests raw content.
def test_search_sends_the_key_and_query_and_never_requests_raw_content() -> None:
    os.environ["TAVILY_API_KEY"] = "test-key-123"
    seen: dict = {}

    # Set up the test scenario for handler.
    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"results": []})

    service = _service(handler)
    try:
        asyncio.run(service.search("CVE junos 21.4"))
    finally:
        asyncio.run(service._client.aclose())
        del os.environ["TAVILY_API_KEY"]

    assert seen["api_key"] == "test-key-123"
    assert seen["query"] == "CVE junos 21.4"
    assert seen["include_raw_content"] is False
    assert seen["include_images"] is False


# Regression case: result content is truncated to stay model friendly.
def test_result_content_is_truncated_to_stay_model_friendly() -> None:
    os.environ["TAVILY_API_KEY"] = "test-key-123"

    # Set up the test scenario for handler.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"results": [{"title": "x", "url": "https://e/", "content": "y" * 5000}]},
        )

    service = _service(handler)
    try:
        result = asyncio.run(service.search("q"))
    finally:
        asyncio.run(service._client.aclose())
        del os.environ["TAVILY_API_KEY"]

    assert len(result["results"][0]["content"]) == 600


# Regression case: missing api key raises configuration error.
def test_missing_api_key_raises_configuration_error() -> None:
    os.environ.pop("TAVILY_API_KEY", None)

    # Set up the test scenario for handler.
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("must not call the API without a key")

    service = _service(handler)
    try:
        with pytest.raises(TavilyConfigurationError):
            asyncio.run(service.search("q"))
    finally:
        asyncio.run(service._client.aclose())


# Regression case: unauthorized response becomes a configuration error.
def test_unauthorized_response_becomes_a_configuration_error() -> None:
    os.environ["TAVILY_API_KEY"] = "wrong-key"

    # Set up the test scenario for handler.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "unauthorized"})

    service = _service(handler)
    try:
        with pytest.raises(TavilyConfigurationError):
            asyncio.run(service.search("q"))
    finally:
        asyncio.run(service._client.aclose())
        del os.environ["TAVILY_API_KEY"]


# Regression case: server error becomes a search error.
def test_server_error_becomes_a_search_error() -> None:
    os.environ["TAVILY_API_KEY"] = "test-key-123"

    # Set up the test scenario for handler.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="internal error")

    service = _service(handler)
    try:
        with pytest.raises(TavilySearchError):
            asyncio.run(service.search("q"))
    finally:
        asyncio.run(service._client.aclose())
        del os.environ["TAVILY_API_KEY"]


# Regression case: disabled service refuses before any network call.
def test_disabled_service_refuses_before_any_network_call() -> None:
    os.environ["TAVILY_API_KEY"] = "test-key-123"
    settings = TavilySettings(enabled=False)

    # Set up the test scenario for handler.
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("must not call the API when disabled")

    service = _service(handler, settings=settings)
    try:
        with pytest.raises(TavilyConfigurationError):
            asyncio.run(service.search("q"))
    finally:
        asyncio.run(service._client.aclose())
        del os.environ["TAVILY_API_KEY"]
