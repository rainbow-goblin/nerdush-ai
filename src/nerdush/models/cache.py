"""Durable, replay-deduplicated cache telemetry in the existing model journal."""

from nerdush.contracts.base import digest
from nerdush.contracts.cache import CacheObservation, CacheReport


class CacheLedger:
    def __init__(self, connect):
        self.connect = connect
        with connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS answer_cache_observations_v1 "
                "(ordinal INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT, operation TEXT, attempt INTEGER, "
                "value TEXT NOT NULL, UNIQUE(scope,operation,attempt))")

    def start(self, task, prompt, attempt):
        scope = task.scope.canonical_json()
        parts = (digest(prompt.system_text), digest([t.model_dump(mode="json") for t in prompt.tools]),
            digest(prompt.stable_catalog_text),
            *(digest([role, text]) for t in prompt.history for role, text in (("user", t.user_text), ("assistant", t.assistant_text))))
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT value FROM answer_cache_observations_v1 WHERE scope=? ORDER BY ordinal DESC LIMIT 1",
                                  (scope,)).fetchone()
            common = 0
            if previous:
                previous = CacheObservation.model_validate_json(previous[0])
                if previous.lineage == prompt.lineage:
                    for before, after in zip(previous.prefix_parts, parts):
                        if before != after:
                            break
                        common += 1
            value = CacheObservation(operation_key=task.operation_key, attempt=attempt, lineage=prompt.lineage,
                prompt_digest=prompt.fingerprint(), logical_prefix_digest=prompt.logical_prefix_digest,
                prefix_parts=parts, common_prefix_parts=common)
            db.execute("INSERT INTO answer_cache_observations_v1(scope,operation,attempt,value) VALUES (?,?,?,?)",
                       (scope, task.operation_key, attempt, value.canonical_json()))

    def finish(self, task, attempt, status, usage):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            key = (task.scope.canonical_json(), task.operation_key, attempt)
            row = db.execute("SELECT value FROM answer_cache_observations_v1 WHERE scope=? AND operation=? AND attempt=?", key).fetchone()
            if row is None:
                raise ValueError("cache_attempt_not_claimed")
            value = CacheObservation.model_validate_json(row[0])
            update = {"status": status}
            if usage is not None:
                update["usage"] = usage
            value = value.model_copy(update=update)
            db.execute("UPDATE answer_cache_observations_v1 SET value=? WHERE scope=? AND operation=? AND attempt=?",
                       (value.canonical_json(), *key))

    def observations(self, scope):
        with self.connect() as db:
            rows = db.execute("SELECT value FROM answer_cache_observations_v1 WHERE scope=? ORDER BY ordinal", (scope.canonical_json(),)).fetchall()
        return tuple(CacheObservation.model_validate_json(r[0]) for r in rows)

    def report(self, scope):
        samples = self.observations(scope)
        reported = [s for s in samples if s.usage.input_tokens is not None and s.usage.cached_input_tokens is not None]
        total = sum(s.usage.input_tokens for s in reported)
        cached = sum(s.usage.cached_input_tokens for s in reported)
        return CacheReport(attempts=len(samples), reported_samples=len(reported), unknown_usage_samples=len(samples) - len(reported),
            reported_input_tokens=total, reported_cached_tokens=cached, cached_fraction=cached / total if total else None)
