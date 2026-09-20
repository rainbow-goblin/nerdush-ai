"""Durable operation claims. Unknown effects are never automatically replayed."""

import asyncio
from nerdush.storage.redis import atomic, require_backend

from nerdush.contracts.acquisition import ToolExecutionRequest, ToolExecutionResult


class OperationConflict(ValueError):
    pass


class RedisOperationJournal:
    def __init__(self, backend):
        self.backend = require_backend(backend)

    async def claim(self, request: ToolExecutionRequest, *, mutation: bool) -> ToolExecutionResult | None:
        return await asyncio.to_thread(self._claim, request, mutation)

    @atomic
    def _claim(self, request, mutation):
        call = request.invocation
        scope = call.scope.canonical_json()
        with self.backend.transaction() as db:
            row = db.get(("operations", scope), call.invocation_id)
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
                prior = db.get(("approvals", scope), grant.approval_id)
                if prior is not None and prior != owner:
                    raise OperationConflict("mutation_approval_already_claimed")
                db.put(("approvals", scope), grant.approval_id, owner, absent=True)
            db.insert(("operations", scope), call.invocation_id, [request.fingerprint(), None])
        return None

    async def complete(self, request: ToolExecutionRequest, result: ToolExecutionResult) -> None:
        if result.request_digest != request.fingerprint():
            raise OperationConflict("tool_journal_result_mismatch")
        await asyncio.to_thread(self._complete, request, result)

    @atomic
    def _complete(self, request, result):
        with self.backend.transaction() as db:
            collection = ("operations", request.invocation.scope.canonical_json())
            row = db.get(collection, request.invocation.invocation_id)
            if row is None or row[0] != request.fingerprint() or row[1] not in (None, result.canonical_json()):
                raise OperationConflict("tool_journal_completion_conflict")
            db.put(collection, request.invocation.invocation_id, [row[0], result.canonical_json()])
