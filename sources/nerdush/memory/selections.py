"""Bounded session-owned final selections, independent of transient query cursors."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import OrderedDict
from hashlib import sha256

from redis.exceptions import RedisError

logger = logging.getLogger(__name__)


class SelectionArchive:
    """Persist only final selected results in Redis; isolated runtimes use bounded memory."""

    def __init__(self, settings, redis=None):
        """Reuse the session Redis connection and the configured bounds."""
        self.settings, self.redis = settings, redis
        self.memory = OrderedDict()

    def key(self, thread_id: str) -> str:
        """Bind storage to the complete tenant/chat/session identity without exposing it."""
        return self.settings.session_result_key_prefix + sha256(thread_id.encode()).hexdigest()

    async def load(self, thread_id: str) -> dict:
        """Restore a final selection with its original source times, never refreshing them."""
        key = self.key(thread_id)
        try:
            if self.redis is not None:
                raw = await asyncio.wait_for(self.redis.get(key), self.settings.session_result_io_timeout_seconds)
            else:
                entry = self.memory.get(key)
                raw = entry[1] if entry and entry[0] > time.monotonic() else None
                if entry and raw is None:
                    self.memory.pop(key, None)
            size = len(raw.encode("utf-8")) if isinstance(raw, str) else len(raw or b"")
            if not raw or size > self.settings.max_session_result_bytes:
                return {}
            value = json.loads(raw)
            if not isinstance(value, dict) or value.get("schema") != "nerdush-selection/v1":
                return {}
            results = value.get("results", {})
            if not isinstance(results, dict) or len(results) > self.settings.max_session_results:
                return {}
            if any(not isinstance(ref, str) or not isinstance(result, dict)
                   or not isinstance(result.get("rows"), list)
                   or any(not isinstance(row, dict) for row in result["rows"])
                   for ref, result in results.items()):
                return {}
            primary = value.get("primary_refs", [])
            if not isinstance(primary, list) or any(ref not in results for ref in primary):
                return {}
            return value
        except (ValueError, TypeError, AttributeError, RecursionError, OSError, RedisError) as exc:
            logger.warning("SELECTION_LOAD_FAILED error_type=%s", type(exc).__name__)
            return {}

    async def save(self, thread_id: str, results: dict, presentation: dict) -> bool:
        """Replace the last final selection atomically; intermediates are never archived."""
        if not results:
            return False
        if len(results) > self.settings.max_session_results:
            logger.warning("SELECTION_NOT_ARCHIVED reason=result_count_limit")
            return False
        previous = await self.load(thread_id)
        retained = OrderedDict(previous.get("results", {}))
        for reference, result in results.items():
            retained[reference] = result
            retained.move_to_end(reference)
        while len(retained) > self.settings.max_session_results:
            retained.popitem(last=False)
        value = {"schema": "nerdush-selection/v1", "results": retained,
                 "primary_refs": list(results), "presentation": presentation, "saved_at": time.time()}
        while True:
            try:
                raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
            except (ValueError, TypeError, RecursionError) as exc:
                logger.warning("SELECTION_SAVE_FAILED error_type=%s", type(exc).__name__)
                return False
            if len(raw) <= self.settings.max_session_result_bytes:
                break
            oldest = next(iter(retained))
            if oldest in results:
                logger.warning("SELECTION_NOT_ARCHIVED reason=bytes_limit bytes=%s", len(raw))
                return False
            retained.popitem(last=False)
        key = self.key(thread_id)
        try:
            if self.redis is not None:
                await asyncio.wait_for(self.redis.set(key, raw, ex=self.settings.session_result_ttl_seconds),
                                       self.settings.session_result_io_timeout_seconds)
            else:
                self.memory[key] = (time.monotonic() + self.settings.session_result_ttl_seconds, raw)
                self.memory.move_to_end(key)
                while len(self.memory) > self.settings.max_session_result_sessions:
                    self.memory.popitem(last=False)
            return True
        except (OSError, TypeError, AttributeError, RedisError) as exc:
            logger.warning("SELECTION_SAVE_FAILED error_type=%s", type(exc).__name__)
            return False

    async def clear(self, thread_id: str) -> None:
        """Explicitly clear the current session's selections with its conversation state."""
        key = self.key(thread_id)
        if self.redis is not None:
            await asyncio.wait_for(self.redis.delete(key), self.settings.session_result_io_timeout_seconds)
        self.memory.pop(key, None)


def selection_context(archive: dict) -> dict:
    """Expose compact schemas and exact facts, rather than reloading full tables into prompts."""
    results = archive.get("results", {})
    primary = [ref for ref in (archive.get("primary_refs") or results) if ref in results]
    return {"previous_result": primary[0] if len(primary) == 1 else None,
            "primary_result_refs": primary,
            "results": [{"result_ref": reference, "primary": reference in primary,
                         "result_handle": result.get("result_handle"),
                         "generation": result.get("generation"),
                         "source_dependencies": result.get("source_dependencies", []),
                         "input_provenance": [{key: value for key, value in entry.items() if key != "input_provenance"}
                                              for entry in result.get("input_provenance", [])],
                         "columns": result.get("columns") or
                         list(dict.fromkeys(key for row in result.get("rows", []) for key in row)),
                         "facts": result.get("facts", {}), "source": result.get("source"),
                         "column_paths": result.get("column_paths", {}),
                         "column_semantics": result.get("column_semantics", {}),
                         "grouping": result.get("grouping", {}),
                         "detail_columns": result.get("group_details", {}).get("source", {}).get("columns", []),
                         "column_metadata": result.get("observations", {}).get("columns", {}),
                         "collected_at": result.get("collected_at"),
                         "observed_at": result.get("observed_at"),
                         "execution_status": result.get("execution_status"),
                         "availability": result.get("availability"),
                         "coverage": {key: result.get("coverage", {}).get(key) for key in ("objects", "fields", "predicates")},
                         "freshness": {"status": result.get("freshness", {}).get("status")},
                         "retained_rows": len(result.get("rows", [])),
                         "query_complete": result.get("query_complete")}
                        for reference, result in results.items()],
            "presentation": archive.get("presentation", {})}
