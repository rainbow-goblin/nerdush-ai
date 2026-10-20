"""Reusable provider reference snapshots; Redis contains metadata only."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from langchain_core.messages import HumanMessage

logger = logging.getLogger("nerdush.llm")
REFERENCE_MARKER = "infrastructure_reference"


class ReferenceBaseUnavailable(ValueError):
    """The model answered but did not supply a usable stored reference response."""


def digest(value: str) -> str:
    """Hash content and identities without retaining secrets in Redis keys."""
    return hashlib.sha256(value.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class ReferenceContext:
    """Hold a request-local complete reference for budgets and portable replay."""

    content: str
    catalogue_hash: str
    map_hash: str
    reserved_output_tokens: int = 0

    def message(self):
        """Mark reference data as derived context so it never enters transcripts."""
        return HumanMessage(content=self.content, additional_kwargs={
            "derived_context": True, "nerdush_context": REFERENCE_MARKER,
            "nerdush_reference_overhead_tokens": self.reserved_output_tokens})


@dataclass(slots=True)
class ReferenceScope:
    """Isolate bases by deployment/account/model and the existing tenant scope."""

    context: ReferenceContext
    manager: ResponseBaseRepository
    tenant: str
    entries: dict


_scope: ContextVar[ReferenceScope | None] = ContextVar("nerdush_reference_context", default=None)


@contextmanager
def reference_context_scope(context, manager, tenant):
    """Pin the same catalogue/map across every candidate and tool continuation."""
    token = _scope.set(ReferenceScope(context, manager, tenant, {}) if context else None)
    try:
        yield
    finally:
        _scope.reset(token)


def current_reference_scope():
    """Return the current snapshot without storing provider state in history."""
    return _scope.get()


async def prepare_reference_base(model):
    """Use an adapter capability without importing another provider's SDK."""
    prepare = getattr(type(model), "prepare_reference_base", None)
    if prepare is not None:
        await prepare(model)


class ResponseBaseRepository:
    """Coalesce lazy creation and persist only replaceable response metadata."""

    def __init__(self, redis, settings, *, logging_enabled=True):
        """Reuse the session Redis connection; keep no graph or message payloads."""
        self.redis, self.settings = redis, settings
        self.logging_enabled = logging_enabled
        self._locks, self._entries = {}, {}

    def key(self, identity, tenant):
        """Namespace by account/connection/model configuration and tenant."""
        return self.settings.redis_prefix + ":" + digest(identity + "\0" + tenant)

    def _valid(self, entry, context):
        """Require both content hashes and a provider-retention deadline."""
        return (isinstance(entry, dict) and isinstance(entry.get("response_id"), str)
                and entry["response_id"].startswith("resp_")
                and entry.get("catalogue_hash") == context.catalogue_hash
                and entry.get("map_hash") == context.map_hash
                and isinstance(entry.get("created_at"), (int, float))
                and 0 <= time.time() - entry["created_at"] < self.settings.retention_seconds)

    async def get_or_create(self, identity, tenant, context, create):
        """Share one successful base between concurrent questions and restarts."""
        key = self.key(identity, tenant)
        async with self._locks.setdefault(key, asyncio.Lock()):
            entry = self._entries.get(key)
            if self._valid(entry, context):
                self._event("reuse", context)
                return entry
            if self.redis is not None:
                try:
                    raw = await asyncio.wait_for(self.redis.get(key), self.settings.metadata_timeout_seconds)
                    entry = json.loads(raw) if raw else None
                except Exception as exc:
                    # Redis availability must not discard a complete local input.
                    logger.warning("RESPONSE_BASE_METADATA_UNAVAILABLE error_type=%s", type(exc).__name__)
                    entry = None
                if self._valid(entry, context):
                    self._entries[key] = entry
                    self._event("reuse_after_restart", context)
                    return entry
            created_at = time.time()
            response = await create()
            identifier = response.response_metadata.get("id")
            if (not isinstance(identifier, str) or not identifier.startswith("resp_")
                    or response.tool_calls or response.response_metadata.get("status", "completed") != "completed"):
                raise ReferenceBaseUnavailable("reference_base_response_not_complete")
            entry = {"response_id": identifier, "created_at": created_at,
                     "catalogue_hash": context.catalogue_hash, "map_hash": context.map_hash}
            self._entries[key] = entry
            if self.redis is not None:
                try:
                    await asyncio.wait_for(self.redis.set(key, json.dumps(entry), ex=self.settings.retention_seconds),
                                           self.settings.metadata_timeout_seconds)
                except Exception as exc:
                    logger.warning("RESPONSE_BASE_METADATA_UNAVAILABLE error_type=%s", type(exc).__name__)
            self._event("created", context)
            return entry

    async def invalidate(self, identity, tenant, response_id):
        """Delete only the rejected base; another caller's newer base survives."""
        key = self.key(identity, tenant)
        async with self._locks.setdefault(key, asyncio.Lock()):
            if self._entries.get(key, {}).get("response_id") == response_id:
                self._entries.pop(key, None)
            if self.redis is not None:
                script = "local v=redis.call('GET',KEYS[1]); if v and cjson.decode(v).response_id == ARGV[1] then return redis.call('DEL',KEYS[1]) end; return 0"
                try:
                    await asyncio.wait_for(self.redis.eval(script, 1, key, response_id), self.settings.metadata_timeout_seconds)
                except Exception as exc:
                    logger.warning("RESPONSE_BASE_METADATA_UNAVAILABLE error_type=%s", type(exc).__name__)

    def _event(self, action, context):
        """Record creation/reuse without response IDs, credentials or graph values."""
        if self.logging_enabled:
            logger.info(json.dumps({"event": "response_base", "action": action,
                "catalogue_hash": context.catalogue_hash, "map_hash": context.map_hash,
                "reference_bytes": len(context.content.encode())}))
