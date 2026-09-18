"""Durable operation claims. Unknown effects are never automatically replayed."""

import asyncio
from contextlib import contextmanager
from pathlib import Path
import sqlite3

from nerdush.contracts.acquisition import ToolExecutionRequest, ToolExecutionResult


class OperationConflict(ValueError):
    pass


class SqliteOperationJournal:
    def __init__(self, path: Path, *, busy_timeout_ms: int):
        if not path.is_absolute() or busy_timeout_ms <= 0:
            raise ValueError("operation journal requires an absolute path and positive timeout")
        self.path, self.timeout = path, busy_timeout_ms / 1000
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE IF NOT EXISTS tool_operations_v1 "
                       "(scope TEXT NOT NULL, id TEXT NOT NULL, request TEXT NOT NULL, "
                       "result TEXT, PRIMARY KEY(scope,id))")
            db.execute("CREATE TABLE IF NOT EXISTS tool_approvals_v1 "
                       "(scope TEXT NOT NULL, id TEXT NOT NULL, owner TEXT NOT NULL, PRIMARY KEY(scope,id))")

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=self.timeout)
        try:
            db.execute("PRAGMA synchronous=FULL")
            with db:
                yield db
        finally:
            db.close()

    async def claim(self, request: ToolExecutionRequest, *, mutation: bool) -> ToolExecutionResult | None:
        return await asyncio.to_thread(self._claim, request, mutation)

    def _claim(self, request, mutation):
        call = request.invocation
        scope = call.scope.canonical_json()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT request,result FROM tool_operations_v1 WHERE scope=? AND id=?",
                             (scope, call.invocation_id)).fetchone()
            if row:
                if row[0] != request.fingerprint():
                    raise OperationConflict("tool_operation_conflict")
                if row[1] is None:
                    raise OperationConflict("tool_operation_requires_reconciliation")
                return ToolExecutionResult.model_validate_json(row[1])
            if mutation:
                grant = request.execution.approval
                if grant is None or call.approval_id != grant.approval_id:
                    raise OperationConflict("mutation_approval_missing")
                # Approval owns this one execution, while each nested invocation
                # has its own claim. This permits multi-step recipes without
                # allowing the same grant to start a second execution.
                owner = request.execution.operation_key + ":" + call.plan_digest
                prior = db.execute("SELECT owner FROM tool_approvals_v1 WHERE scope=? AND id=?",
                                   (scope, grant.approval_id)).fetchone()
                if prior and prior[0] != owner:
                    raise OperationConflict("mutation_approval_already_claimed")
                db.execute("INSERT OR IGNORE INTO tool_approvals_v1 VALUES (?,?,?)", (scope, grant.approval_id, owner))
            db.execute("INSERT INTO tool_operations_v1 VALUES (?,?,?,NULL)",
                       (scope, call.invocation_id, request.fingerprint()))
        return None

    async def complete(self, request: ToolExecutionRequest, result: ToolExecutionResult) -> None:
        if result.request_digest != request.fingerprint():
            raise OperationConflict("tool_journal_result_mismatch")
        await asyncio.to_thread(self._complete, request, result)

    def _complete(self, request, result):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT request,result FROM tool_operations_v1 WHERE scope=? AND id=?",
                (request.invocation.scope.canonical_json(), request.invocation.invocation_id)).fetchone()
            if row is None or row[0] != request.fingerprint() or row[1] not in (None, result.canonical_json()):
                raise OperationConflict("tool_journal_completion_conflict")
            db.execute("UPDATE tool_operations_v1 SET result=? WHERE scope=? AND id=?",
                (result.canonical_json(), request.invocation.scope.canonical_json(), request.invocation.invocation_id))
