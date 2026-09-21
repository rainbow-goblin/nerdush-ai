"""Plan-bound source invocation, pagination, explicit retries and durable claims."""

import asyncio
import inspect
import logging
import time
from datetime import datetime, timezone

from nerdush.contracts.acquisition import (
    SourcePage,
    SourcePageRequest,
    ToolExecutionRequest,
    ToolExecutionResult,
)
from nerdush.contracts.base import FrozenValue, JsonObject
from nerdush.contracts.engine_checks import EngineViolation
from nerdush.contracts.engines import ActionToolRequest, ActionToolResult
from nerdush.contracts.identity import Problem
from nerdush.contracts.invariants import check_tool_result
from nerdush.evidence.service import EvidenceService
from nerdush.observability.logging import diagnostics, safe_diagnostic_payload

from .authority import AuthorityGuard
from .scheduling import ResourceScheduler, SingleFlight

logger = logging.getLogger(__name__)


def async_handler(handler):
    return inspect.iscoroutinefunction(handler) or inspect.iscoroutinefunction(getattr(handler, "__call__", None))


def _duration(started: float, policy) -> str:
    return f" duration_ms={(time.perf_counter() - started) * 1000:.3f}" if policy.timings else ""


def _tool_context(request: ToolExecutionRequest, policy, *, arguments: bool = False) -> str:
    call = request.invocation
    fields = ["stage=execution", f"tool_name={call.tool_id}", f"origin={call.origin}"]
    if policy.request_ids:
        fields.extend((f"tool_call_id={call.invocation_id}", f"turn_id={call.turn_id}",
                       f"operation_key={request.execution.operation_key}"))
    if arguments and policy.tool_arguments:
        fields.append("arguments=" + safe_diagnostic_payload(call.arguments.unpack()))
    return " ".join(fields)


def _result_context(result: ToolExecutionResult, policy) -> str:
    envelope = result.envelope
    refs = (*envelope.raw_refs, *envelope.projection_refs)
    size = 0 if result.value is None else len(result.value.encoded.encode("utf-8"))
    fields = [f"status={envelope.status}", f"result_bytes={size}",
              f"evidence_refs={len(refs)}", f"observations={len(result.observations)}"]
    if policy.tool_results and result.value is not None:
        fields.append("result=" + safe_diagnostic_payload(result.value.unpack()))
    return " ".join(fields)


class ToolRuntime:
    def __init__(self, catalog, *, artifacts, journal, authority, policy, clock=None):
        self.catalog, self.artifacts, self.journal, self.policy = catalog, artifacts, journal, policy
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.guard = AuthorityGuard(catalog, authority, self.clock)
        self.scheduler, self.flight = ResourceScheduler(policy), SingleFlight()
        self.evidence = EvidenceService(catalog, artifacts, self.clock)
        self.mergers = {m.tool_id: m.function_id for m in policy.page_mergers}
        for tool_id, function_id in self.mergers.items():
            tool, function = catalog.lookup("tools", tool_id), catalog.lookup("functions", function_id)
            if function.kind != "reducer" or function.output_schema != tool.output_schema:
                raise ValueError("page merger must be a registered reducer with the tool output schema")

    def remaining(self, execution):
        limit = min(execution.deadline_at, execution.plan.authority_valid_until)
        remaining = (limit - self.clock()).total_seconds()
        if remaining <= 0:
            raise EngineViolation("source_execution_deadline_expired")
        return remaining

    async def invoke_action_tool(self, request: ActionToolRequest) -> ActionToolResult:
        request = ActionToolRequest.model_validate(request)
        response = await self.invoke(ToolExecutionRequest(execution=request.action.execution,
            invocation=request.invocation, target_ids=request.target_ids, requirement_ids=request.requirement_ids))
        return ActionToolResult(request_digest=request.fingerprint(), envelope=response.envelope,
            value=response.value, output_ref=response.output_ref, observations=response.observations)

    async def invoke(self, request: ToolExecutionRequest) -> ToolExecutionResult:
        request = ToolExecutionRequest.model_validate(request)
        policy, started = diagnostics(), time.perf_counter()
        context = _tool_context(request, policy)
        if policy.tool_calls:
            logger.debug("V2_TOOL_CALL_START %s",
                         _tool_context(request, policy, arguments=True))
        try:
            async with asyncio.timeout(self.remaining(request.execution)):
                # Reauthorize even callers joining an existing flight or reading a receipt.
                await self.guard.tool(request)
                result = await self.flight.run(request.fingerprint(), lambda: self._invoke(request))
                await self.guard.tool(request)
        except asyncio.CancelledError:
            if policy.tool_calls:
                logger.debug("V2_TOOL_CALL_CANCELLED %s%s", context,
                             _duration(started, policy))
            raise
        except TimeoutError as error:
            if policy.tool_calls:
                logger.warning("V2_TOOL_CALL_TIMEOUT %s%s error_type=%s", context,
                               _duration(started, policy), type(error).__name__,
                               exc_info=policy.exception_tracebacks)
            raise
        except Exception as error:
            if policy.tool_calls:
                logger.warning("V2_TOOL_CALL_FAILED %s%s error_type=%s", context,
                               _duration(started, policy), type(error).__name__,
                               exc_info=policy.exception_tracebacks)
            raise
        if policy.tool_calls:
            logger.debug("V2_TOOL_CALL_COMPLETE %s%s %s", context,
                         _duration(started, policy), _result_context(result, policy))
        return result

    async def _invoke(self, request):
        spec = await self.guard.tool(request)
        binding = self.catalog.handler(spec.handler_id)
        if (binding.spec.kind, binding.spec.input_schema, binding.spec.output_schema) != (
                "tool", spec.input_schema, spec.output_schema) or not async_handler(binding.implementation):
            raise EngineViolation("source_handler_requires_typed_async_adapter")
        provided = {p for r in self.catalog.manifest.resources for c in r.collectors
                    if c.tool_id == spec.tool_id for p in c.data_paths}
        if any(r.key.data_path not in provided for r in request.execution.plan.evidence
               if r.requirement_id in request.requirement_ids):
            raise EngineViolation("source_did_not_declare_requested_path")
        async with self.scheduler.slot(request.execution, spec.resource_lane, request.target_ids):
            await self.guard.tool(request)
            cached = await self.journal.claim(request, mutation=spec.effect == "mutate")
            if cached is not None:
                check_tool_result(request.invocation, cached.envelope)
                for ref in (*cached.envelope.raw_refs, *cached.envelope.projection_refs):
                    await self.artifacts.read(request.invocation.scope, ref)
                policy = diagnostics()
                identity = (f" invocation={request.invocation.invocation_id}"
                            if policy.request_ids else "")
                logger.info("V2_TOOL_REPLAY tool=%s%s", spec.tool_id, identity)
                if policy.tool_calls and policy.cache_usage:
                    logger.debug("V2_TOOL_CACHE_HIT %s", _tool_context(request, policy))
                return cached
            policy = diagnostics()
            if policy.tool_calls and policy.cache_usage:
                logger.debug("V2_TOOL_CACHE_MISS %s", _tool_context(request, policy))
            pages, refs, seen, cursor, issue, unknown = [], [], set(), None, None, False
            plan = request.execution.plan
            requirements = tuple(r for r in plan.evidence if r.requirement_id in request.requirement_ids)
            targets = tuple(t for t in plan.targets if t.target_id in request.target_ids)
            retry = self.catalog.lookup("retries", spec.retry_policy_id)
            try:
                async with asyncio.timeout(min(spec.timeout_ms / 1000, self.remaining(request.execution))):
                    while True:
                        source = SourcePageRequest(invocation=request.invocation, targets=targets, requirements=requirements,
                            deadline_at=min(request.execution.deadline_at, plan.authority_valid_until), cursor=cursor)
                        for attempt in range(retry.max_attempts):
                            attempt_started = time.perf_counter()
                            attempt_context = (_tool_context(request, policy)
                                + f" page_index={len(pages)} attempt={attempt + 1}")
                            if policy.tool_calls:
                                logger.debug("V2_TOOL_ATTEMPT_START %s", attempt_context)
                            try:
                                await self.guard.tool(request)
                                page = SourcePage.model_validate(await binding.implementation(source))
                                await self.guard.tool(request)
                                if page.request_digest != source.fingerprint():
                                    raise EngineViolation("source_page_request_changed")
                                self.evidence.check_page(request, page, spec)
                            except asyncio.CancelledError:
                                if policy.tool_calls:
                                    logger.debug("V2_TOOL_ATTEMPT_CANCELLED %s%s", attempt_context,
                                                 _duration(attempt_started, policy))
                                raise
                            except TimeoutError as error:
                                if policy.tool_calls:
                                    logger.warning("V2_TOOL_ATTEMPT_TIMEOUT %s%s error_type=%s",
                                        attempt_context, _duration(attempt_started, policy),
                                        type(error).__name__, exc_info=policy.exception_tracebacks)
                                raise
                            except Exception as error:
                                if policy.tool_calls:
                                    logger.warning("V2_TOOL_ATTEMPT_FAILED %s%s error_type=%s",
                                        attempt_context, _duration(attempt_started, policy),
                                        type(error).__name__, exc_info=policy.exception_tracebacks)
                                raise
                            # Retry only explicit failures with no partial data, and
                            # only an idempotent read. Never retry mutation effects.
                            again = (spec.effect == "read" and spec.idempotent and page.status == "error"
                                and page.value is None and page.problem.retryable
                                and page.problem.code in retry.retryable_codes and attempt + 1 < retry.max_attempts)
                            if policy.tool_calls:
                                logger.debug("V2_TOOL_ATTEMPT_COMPLETE %s%s status=%s retry=%s",
                                    attempt_context, _duration(attempt_started, policy),
                                    page.status, str(again).lower())
                            if not again:
                                break
                            await self.evidence.retain(request.invocation,
                                "retry:" + str(len(pages)) + ":" + str(attempt), "source_attempt",
                                JsonObject.from_value(page.schema_id, page.model_dump(mode="json")))
                            backoff = min(retry.max_backoff_ms, retry.initial_backoff_ms * 2 ** attempt)
                            await asyncio.sleep(backoff / 1000)
                        refs.append(await self.evidence.record_page(request, page, len(pages)))
                        pages.append(page)
                        if page.status != "ok":
                            issue = page.problem
                            break
                        if page.next_cursor is None:
                            break
                        if spec.effect == "mutate":
                            issue = Problem(code="action_tool_outcome_unknown", message="Mutation returned unsupported pagination; reconcile its effect.")
                            unknown = True
                            break
                        if page.next_cursor in seen:
                            issue = Problem(code="source_cursor_cycle", message="The source repeated a pagination cursor.")
                            break
                        seen.add(page.next_cursor)
                        cursor = page.next_cursor
            except asyncio.CancelledError:
                # The durable started claim survives; previously retained pages survive.
                raise
            except EngineViolation:
                raise
            except Exception:
                unknown = True
                issue = Problem(code="action_tool_outcome_unknown" if spec.effect == "mutate" else "source_outcome_unknown",
                                message="The source did not confirm its outcome; automatic replay is disabled.")
            complete = issue is None and bool(pages) and pages[-1].next_cursor is None
            value = None
            values = tuple(p.value for p in pages if p.value is not None)
            if complete:
                try:
                    value = values[0] if len(values) == 1 else await self._merge(request, spec, values)
                except Exception:
                    issue = Problem(code="source_page_merge_failed", message="Full raw pages were retained but their declared reducer failed.")
            elif len(values) == 1:
                value = values[0]
            await self.guard.tool(request)
            result = await self.evidence.finish(request, pages, refs, value=value, complete=complete, problem=issue)
            # Unknown operations remain started, requiring explicit reconciliation.
            if not unknown:
                await self.journal.complete(request, result)
            logger.info("V2_TOOL_COLLECTED tool=%s targets=%d pages=%d complete=%s status=%s",
                        spec.tool_id, len(targets), len(pages), complete, result.envelope.status)
            return result

    async def _merge(self, request, tool, values):
        function_id = self.mergers.get(tool.tool_id)
        if function_id is None:
            raise EngineViolation("paginated_tool_reducer_missing")
        function = self.catalog.lookup("functions", function_id)
        if not any(r.capability_id in request.execution.plan.capability_ids and
                   any(f.function_id == function_id for f in r.functions) for r in self.catalog.manifest.resources):
            raise EngineViolation("page_reducer_outside_plan")
        payload = JsonObject.from_value(function.input_schema, {"pages": [v.unpack() for v in values]})
        data = self.catalog.validate_payload(payload)
        binding = self.catalog.handler(function.handler_id)
        if async_handler(binding.implementation):
            result = await binding.implementation(data)
        else:
            result = await asyncio.to_thread(binding.implementation, data)
        if isinstance(result, JsonObject):
            output = result
        elif isinstance(result, FrozenValue):
            output = JsonObject.from_value(function.output_schema, result.model_dump(mode="json"))
        else:
            raise EngineViolation("page_reducer_output_not_typed")
        if output.schema_ref != tool.output_schema:
            raise EngineViolation("page_reducer_output_schema_changed")
        self.catalog.validate_payload(output)
        return output
