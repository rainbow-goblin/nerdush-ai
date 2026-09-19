"""Plan-bound retrieval, retained citations and isolated knowledge/style delivery."""

import asyncio
import logging

from nerdush.contracts.acquisition import RetrievalResult
from nerdush.contracts.base import JsonObject, digest
from nerdush.contracts.context import KnowledgeBundle, KnowledgeItem, StyleExample
from nerdush.contracts.engine_checks import EngineViolation
from nerdush.contracts.engines import ArtifactWrite, RetrievedStyle
from nerdush.contracts.identity import Problem
from nerdush.contracts.knowledge import KnowledgeQuery, KnowledgeSearchRequest, KnowledgeSearchResult
from nerdush.contracts.planning import RetrievalRequest

logger = logging.getLogger(__name__)


class KnowledgeRetrievalService:
    def __init__(self, catalog, *, artifacts, guard, clock):
        self.catalog, self.artifacts, self.guard, self.clock = catalog, artifacts, guard, clock

    async def retrieve(self, execution, request: RetrievalRequest) -> RetrievalResult:
        request = RetrievalRequest.model_validate(request)
        plan = execution.plan
        binding = digest([execution.fingerprint(), request.fingerprint()])
        try:
            if request not in plan.retrievals or plan.knowledge.mode == "disabled":
                raise EngineViolation("unplanned_knowledge_retrieval")
            spec = await self.guard.check(execution, "rag_collections", request.source_id,
                                          tuple(t.target_id for t in plan.targets))
            if (spec.authority, spec.input_schema) != (request.authority, request.arguments.schema_ref):
                raise EngineViolation("retrieval_declaration_changed")
            query = self.catalog.validate_payload(request.arguments)
            if not isinstance(query, KnowledgeQuery) or spec.output_schema != "nerdush.knowledge-search-result/v1":
                raise EngineViolation("knowledge_handler_schema_mismatch")
            handler = self.catalog.handler(spec.handler_id).implementation
            if not callable(getattr(handler, "revalidate", None)):
                raise EngineViolation("knowledge_handler_missing_revalidation")
            grant = await self.guard.current(execution)
            source_request = KnowledgeSearchRequest(retrieval_digest=binding, source_id=request.source_id,
                authority=request.authority, grant=grant, query=query, as_of=self.clock(),
                deadline_at=execution.deadline_at,
                max_age_seconds=self.catalog.lookup("freshness", spec.freshness_policy_id).max_age_seconds)
            # The broker also enforces queue-inclusive operational deadlines.
            remaining = min(spec.timeout_ms / 1000, (execution.deadline_at - self.clock()).total_seconds())
            if remaining <= 0:
                raise EngineViolation("knowledge_deadline_expired")
            async with asyncio.timeout(remaining):
                result = await self._search(execution, source_request, spec, handler)
                for p in result.passages:
                    if (p.source_id != request.source_id or p.query_digest != query.fingerprint()
                            or p.retrieved_at != source_request.as_of or p.authority not in {request.authority, "unverified"}
                            or request.authority == "style_only" and p.authority != "style_only"):
                        raise EngineViolation("knowledge_passage_binding_changed")
                await self._current(execution, source_request)
                await handler.revalidate(source_request, result, self.clock())
                items, styles = [], []
                for passage in result.passages:
                    payload = JsonObject.from_value(passage.schema_id, passage.model_dump(mode="json"))
                    ref = await self.artifacts.retain(ArtifactWrite(scope=plan.scope,
                        operation_key="knowledge:" + digest([binding, payload.fingerprint()]),
                        data_type="knowledge_passage", payload=payload))
                    if passage.authority == "style_only":
                        styles.append(RetrievedStyle(source_id=request.source_id,
                            example=StyleExample(reference=ref, text=passage.text)))
                    else:
                        items.append(KnowledgeItem(item_id="knowledge:" + passage.fingerprint(), source=request.source_id,
                            authority=passage.authority, reference=ref, retrieved_at=passage.retrieved_at,
                            excerpt=passage.text, score=passage.score))
                # Retention may yield to a document update/revocation. Recheck before exposure.
                await self._current(execution, source_request)
                await handler.revalidate(source_request, result, self.clock())
                logger.info("V2_KNOWLEDGE_RETRIEVED source=%s request=%s status=%s items=%d style=%d index=%s",
                    request.source_id, binding, result.status, len(items), len(styles), result.index_digest)
                return RetrievalResult(request_digest=binding,
                    knowledge=KnowledgeBundle(scope=plan.scope, requested_sources=(request.source_id,),
                        status=result.status, items=tuple(items), problems=result.problems), style=tuple(styles))
        except Exception as exc:
            code = str(exc) if isinstance(exc, EngineViolation) else "knowledge_deadline_expired" if isinstance(exc, TimeoutError) else "knowledge_source_failed"
            return RetrievalResult(request_digest=binding,
                knowledge=KnowledgeBundle(scope=plan.scope, requested_sources=(request.source_id,), status="failed",
                    problems=(Problem(code=code, message="The planned knowledge source did not return current authorized material."),)))

    async def _current(self, execution, request):
        await self.guard.check(execution, "rag_collections", request.source_id,
                               tuple(t.target_id for t in execution.plan.targets))
        if await self.guard.current(execution) != request.grant:
            raise EngineViolation("knowledge_authority_changed")

    async def _search(self, execution, request, spec, handler):
        retry = self.catalog.lookup("retries", spec.retry_policy_id)
        delay_ms = retry.initial_backoff_ms
        for attempt in range(retry.max_attempts):
            await self._current(execution, request)
            result = KnowledgeSearchResult.model_validate(await handler(request))
            self.catalog.validate_payload(JsonObject.from_value(spec.output_schema, result.model_dump(mode="json")))
            if result.request_digest != request.fingerprint():
                raise EngineViolation("knowledge_search_binding_changed")
            known_retry = (result.status == "failed" and bool(result.problems)
                and all(p.retryable and p.code in retry.retryable_codes for p in result.problems))
            if not known_retry or attempt + 1 == retry.max_attempts:
                return result
            await asyncio.sleep(delay_ms / 1000)
            delay_ms = min(retry.max_backoff_ms, delay_ms * 2)
        raise AssertionError("retry policy requires at least one attempt")
