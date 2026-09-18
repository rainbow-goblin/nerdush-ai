"""Retain full pages and independently typed projections; prove exact coverage."""

from datetime import timedelta

from nerdush.contracts.acquisition import CollectionReceipt, EvidenceIndex, EvidenceProjection, ToolExecutionResult
from nerdush.contracts.base import JsonObject
from nerdush.contracts.engine_checks import EngineViolation
from nerdush.contracts.engines import ArtifactWrite
from nerdush.contracts.evidence import EvidenceObservation
from nerdush.contracts.execution import ToolResult
from nerdush.contracts.identity import Problem


class EvidenceService:
    def __init__(self, catalog, artifacts, clock):
        self.catalog, self.artifacts, self.clock = catalog, artifacts, clock

    async def retain(self, call, suffix, kind, payload):
        return await self.artifacts.retain(ArtifactWrite(scope=call.scope,
            operation_key=call.invocation_id + ":" + suffix, data_type=kind, payload=payload))

    def check_page(self, request, page, spec):
        if page.value is not None:
            if page.value.schema_ref != spec.output_schema:
                raise EngineViolation("source_output_schema_changed")
            self.catalog.validate_payload(page.value)
        expected = {r.key: r for r in request.execution.plan.evidence if r.requirement_id in request.requirement_ids}
        for fact in page.facts:
            if fact.key not in expected:
                raise EngineViolation("source_evidence_scope_changed")
            if fact.observed_at is not None and fact.observed_at > self.clock():
                raise EngineViolation("source_observation_from_future")
            path = self.catalog.lookup("data_paths", fact.key.data_path)
            kind = self.catalog.lookup("data_types", path.type_id)
            if fact.value is not None:
                if fact.value.schema_ref != kind.schema_ref:
                    raise EngineViolation("source_projection_schema_changed")
                self.catalog.validate_payload(fact.value)

    async def record_page(self, request, page, number):
        payload = JsonObject.from_value(page.schema_id, page.model_dump(mode="json"))
        return await self.retain(request.invocation, "page:" + str(number), "source_page", payload)

    async def finish(self, request, pages, page_refs, *, value, complete, problem):
        call, plan, now = request.invocation, request.execution.plan, self.clock()
        receipt = CollectionReceipt(scope=plan.scope, invocation_id=call.invocation_id,
            tool_id=call.tool_id, input_digest=call.arguments.fingerprint(), complete=complete,
            pages=tuple(page_refs), problem=None if complete else problem)
        receipt_ref = await self.retain(call, "collection", "collection_receipt",
                                        JsonObject.from_value(receipt.schema_id, receipt.model_dump(mode="json")))
        raw_refs = [*page_refs, receipt_ref]
        output_ref = None
        if value is not None:
            output_ref = await self.retain(call, "output", "tool_raw", value)
            raw_refs.append(output_ref)
        observations, projection_refs = [], []
        requirements = tuple(r for r in plan.evidence if r.requirement_id in request.requirement_ids)
        for req in requirements:
            facts = [f for p in pages for f in p.facts if f.key == req.key]
            fragments = tuple(f.value for f in facts if f.value is not None)
            times = [f.observed_at for f in facts if f.observed_at is not None]
            observed_at = min(times) if times else None
            path = self.catalog.lookup("data_paths", req.key.data_path)
            freshness = self.catalog.lookup("freshness", path.freshness_policy_id)
            ends = [f.fresh_until for f in facts if f.fresh_until is not None]
            if observed_at is not None:
                ends.append(observed_at + timedelta(seconds=freshness.max_age_seconds))
            fresh_until = min(ends) if ends else None
            issue = None
            if not complete:
                status = "truncated" if observed_at is not None and fragments else "source_failed"
                issue = problem
            elif not facts:
                status, issue = "unresolved", Problem(code="source_evidence_missing",
                    message="The source returned no explicit observation for this requirement.", related_ids=(req.requirement_id,))
            elif any(f.status not in {"present", "absent_by_state", "not_applicable"} for f in facts):
                bad = next(f for f in facts if f.status not in {"present", "absent_by_state", "not_applicable"})
                status, issue = bad.status, bad.problem
            elif len({f.status for f in facts}) != 1:
                status, issue = "unresolved", Problem(code="source_evidence_conflict",
                    message="The collected pages disagree about evidence availability.")
            else:
                status = facts[0].status
                if (fresh_until is not None and fresh_until <= now or req.max_age_seconds is not None and
                        observed_at is not None and (now - observed_at).total_seconds() > req.max_age_seconds):
                    status, issue = "stale", Problem(code="source_evidence_stale",
                        message="Evidence is outside its required freshness window.")
            observations.append(EvidenceObservation(requirement_id=req.requirement_id, key=req.key,
                source=call.tool_id, status=status, raw=receipt_ref, observed_at=observed_at,
                fresh_until=fresh_until, problem=issue))
            projection = EvidenceProjection(scope=plan.scope, requirement_id=req.requirement_id,
                key=req.key, raw_refs=(receipt_ref,), fragments=fragments,
                complete=complete and status in req.acceptable_statuses)
            projection_refs.append(await self.retain(call, "projection:" + req.requirement_id,
                "evidence_projection", JsonObject.from_value(projection.schema_id, projection.model_dump(mode="json"))))
        good = {"present", "absent_by_state", "not_applicable"}
        acceptable = all(o.status in req.acceptable_statuses and o.status in good
                         for req, o in zip(requirements, observations) if req.mandatory)
        if complete and value is not None and problem is None and acceptable:
            status = "ok"
        else:
            status = "partial" if pages else "error"
            problem = problem or Problem(code="source_evidence_incomplete",
                                          message="The tool did not deliver complete required evidence.")
        index = EvidenceIndex(scope=plan.scope, collection=receipt_ref,
                              projections=tuple(projection_refs), output=output_ref)
        raw_refs.append(await self.retain(call, "index", "evidence_index",
            JsonObject.from_value(index.schema_id, index.model_dump(mode="json"))))
        return ToolExecutionResult(request_digest=request.fingerprint(), value=value, output_ref=output_ref,
            observations=tuple(observations), envelope=ToolResult(invocation_id=call.invocation_id,
                turn_id=call.turn_id, scope=call.scope, status=status, raw_refs=tuple(dict.fromkeys(raw_refs)),
                projection_refs=tuple(projection_refs), problem=problem))
