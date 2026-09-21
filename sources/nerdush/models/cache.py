"""Durable, replay-deduplicated cache telemetry in the existing model journal."""

import logging

from nerdush.storage.redis import atomic, require_backend
from nerdush.contracts.base import digest
from nerdush.contracts.cache import CacheObservation, CacheReport
from nerdush.observability.logging import diagnostics

logger = logging.getLogger(__name__)


class CacheLedger:
    def __init__(self, backend):
        self.backend = require_backend(backend)

    @atomic
    def start(self, task, prompt, attempt):
        scope = task.scope.canonical_json()
        parts = (digest(prompt.system_text), digest([t.model_dump(mode="json") for t in prompt.tools]),
            digest(prompt.stable_catalog_text),
            *(digest([role, text]) for t in prompt.history for role, text in (("user", t.user_text), ("assistant", t.assistant_text))))
        with self.backend.transaction() as db:
            rows = db.values(("cache", scope))
            previous = rows[-1] if rows else None
            common = 0
            if previous:
                previous = CacheObservation.model_validate_json(previous)
                if previous.lineage == prompt.lineage:
                    for before, after in zip(previous.prefix_parts, parts):
                        if before != after:
                            break
                        common += 1
            value = CacheObservation(operation_key=task.operation_key, attempt=attempt, lineage=prompt.lineage,
                prompt_digest=prompt.fingerprint(), logical_prefix_digest=prompt.logical_prefix_digest,
                prefix_parts=parts, common_prefix_parts=common)
            db.insert(("cache", scope), [task.operation_key, attempt], value.canonical_json())
        if diagnostics().cache_usage:
            logger.debug("LLM_CACHE_ATTEMPT_START provider=%s model=%s attempt=%s common_prefix_parts=%s",
                         prompt.lineage.provider_id, prompt.lineage.model_id,
                         attempt + 1, common)

    @atomic
    def finish(self, task, attempt, status, usage):
        with self.backend.transaction() as db:
            key = (task.scope.canonical_json(), task.operation_key, attempt)
            row = db.get(("cache", key[0]), list(key[1:]))
            if row is None:
                raise ValueError("cache_attempt_not_claimed")
            value = CacheObservation.model_validate_json(row)
            update = {"status": status}
            if usage is not None:
                update["usage"] = usage
            value = value.model_copy(update=update)
            db.put(("cache", key[0]), list(key[1:]), value.canonical_json())
        if diagnostics().cache_usage:
            logger.info("LLM_CACHE_ATTEMPT_COMPLETE provider=%s model=%s attempt=%s status=%s input_tokens=%s cached_input_tokens=%s",
                value.lineage.provider_id, value.lineage.model_id, attempt + 1,
                status, value.usage.input_tokens, value.usage.cached_input_tokens)

    @atomic
    def observations(self, scope):
        with self.backend.transaction() as db:
            rows = db.values(("cache", scope.canonical_json()))
        return tuple(CacheObservation.model_validate_json(r) for r in rows)

    def report(self, scope):
        samples = self.observations(scope)
        reported = [s for s in samples if s.usage.input_tokens is not None and s.usage.cached_input_tokens is not None]
        total = sum(s.usage.input_tokens for s in reported)
        cached = sum(s.usage.cached_input_tokens for s in reported)
        return CacheReport(attempts=len(samples), reported_samples=len(reported), unknown_usage_samples=len(samples) - len(reported),
            reported_input_tokens=total, reported_cached_tokens=cached, cached_fraction=cached / total if total else None)
