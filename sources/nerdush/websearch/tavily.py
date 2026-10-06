"""General-purpose web search via the Tavily API.

Distinct from every other integration in this project: it is not
infrastructure evidence with Check_MK-grade freshness guarantees, it is not
resolved through the topology/canonical-host machinery, and its API key is
never parsed into settings -- it is read from the TAVILY_API_KEY environment
variable at call time, matching how every other secret in this project is
resolved lazily (see ConnectionSettings.api_key_env / models/registry.py
_api_key) rather than stored on a config object.
"""

from __future__ import annotations

import os
import time
from typing import Any

import httpx

from nerdush.config import TavilySettings

SCHEMA = "tavily-search/v1"
_API_KEY_ENV = "TAVILY_API_KEY"

# Tavily's own raw_content field can return full page text per result --
# exactly the kind of unbounded payload that tool_serialization's
# model-result budget exists to catch. Never request or forward it here;
# a future dedicated "fetch page" tool is the right place for full content,
# not a search result meant to stay compact for the model.
_MAX_CONTENT_CHARS = 600


class TavilyConfigurationError(RuntimeError):
    """Raised when TAVILY_API_KEY is unset or the service is disabled."""


class TavilySearchError(RuntimeError):
    """Raised for a non-2xx response from the Tavily API."""


# Resolve api key.
def _resolve_api_key() -> str:
    key = os.environ.get(_API_KEY_ENV, "").strip()
    if not key:
        raise TavilyConfigurationError(
            f"Web search requires the {_API_KEY_ENV} environment variable"
        )
    return key


class TavilySearchService:
    """Thin async wrapper around Tavily's /search endpoint.

    One instance is shared across requests; construct it once at startup
    and pass it into build_agent_tools, the same way every other external
    integration in this project is wired (see PfSenseConfigService,
    NetworkProbeService).
    """

    # Initialize TavilySearchService from the supplied settings and collaborators.
    def __init__(
        self,
        settings: TavilySettings,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self._owns_client = client is None
        self._client = client

    # Produce aclose for this module's workflow.
    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()

    # Search for the requested value.
    async def search(
        self,
        query: str,
        *,
        max_results: int | None = None,
        search_depth: str | None = None,
        topic: str = "general",
        include_domains: list[str] | None = None,
        exclude_domains: list[str] | None = None,
        include_answer: bool = False,
    ) -> dict[str, Any]:
        if not self.settings.enabled:
            raise TavilyConfigurationError("Web search is disabled in configuration")
        query = str(query or "").strip()
        if not query:
            raise ValueError("query must not be empty")

        payload: dict[str, Any] = {
            "api_key": _resolve_api_key(),
            "query": query,
            "max_results": int(max_results or self.settings.default_max_results),
            "search_depth": str(search_depth or self.settings.default_search_depth),
            "topic": topic,
            "include_answer": bool(include_answer),
            # Deliberately always false -- see _MAX_CONTENT_CHARS above.
            "include_raw_content": False,
            "include_images": False,
        }
        if include_domains:
            payload["include_domains"] = list(include_domains)
        if exclude_domains:
            payload["exclude_domains"] = list(exclude_domains)

        if self._client is None:
            self._client = httpx.AsyncClient(base_url=self.settings.base_url, timeout=self.settings.timeout_seconds)
        started = time.monotonic()
        try:
            response = await self._client.post("/search", json=payload)
        except httpx.TimeoutException as exc:
            raise TavilySearchError(f"tavily_timeout: {exc}") from exc
        except httpx.HTTPError as exc:
            raise TavilySearchError(f"tavily_request_failed: {exc}") from exc
        duration_ms = round((time.monotonic() - started) * 1000, 1)

        if response.status_code == 401:
            raise TavilyConfigurationError("Tavily rejected the API key (401)")
        if response.status_code >= 400:
            raise TavilySearchError(
                f"tavily_http_{response.status_code}: {response.text[:200]}"
            )

        body = response.json()
        results = [
            {
                "title": str(item.get("title", ""))[:200],
                "url": str(item.get("url", "")),
                "content": str(item.get("content", ""))[:_MAX_CONTENT_CHARS],
                "score": item.get("score"),
            }
            for item in body.get("results", [])
            if isinstance(item, dict)
        ]
        return {
            "schema": SCHEMA,
            "query": query,
            "answer": body.get("answer") if include_answer else None,
            "results": results,
            "result_count": len(results),
            "duration_ms": duration_ms,
        }
