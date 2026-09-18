"""Acquisition/storage contracts. No model budget is a collection limit."""

from __future__ import annotations

from typing import Literal, Protocol, Self
from pydantic import model_validator

from .base import Digest, FrozenValue, Identifier, JsonObject, NonNegative, Positive, Text, Timestamp, unique
from .context import KnowledgeBundle
from .engines import RetrievedStyle
from .evidence import EvidenceKey, EvidenceObservation, EvidenceRequirement, EvidenceStatus
from .execution import ToolInvocation, ToolResult
from .identity import ArtifactRef, Problem, Scope, TargetRef
from .lifecycle import ExecutionRoundRequest
from .planning import PlanningAuthority, RetrievalRequest


class ResourceLane(FrozenValue):
    lane: Identifier
    concurrency: Positive


class PageMergeBinding(FrozenValue):
    tool_id: Identifier
    function_id: Identifier


class AcquisitionPolicy(FrozenValue):
    schema_id: Literal["nerdush.acquisition-policy/v1"] = "nerdush.acquisition-policy/v1"
    revision: Identifier
    concurrency: Positive
    default_lane_concurrency: Positive
    per_target_concurrency: Positive
    lanes: tuple[ResourceLane, ...] = ()
    page_mergers: tuple[PageMergeBinding, ...] = ()
    sqlite_busy_timeout_ms: Positive

    @model_validator(mode="after")
    def distinct_lanes(self) -> Self:
        unique(tuple(l.lane for l in self.lanes), "resource lanes")
        unique(tuple(m.tool_id for m in self.page_mergers), "page mergers")
        return self


class ToolExecutionRequest(FrozenValue):
    schema_id: Literal["nerdush.tool-execution-request/v1"] = "nerdush.tool-execution-request/v1"
    execution: ExecutionRoundRequest
    invocation: ToolInvocation
    target_ids: tuple[Identifier, ...]
    requirement_ids: tuple[Identifier, ...] = ()

    @model_validator(mode="after")
    def planned_scope(self) -> Self:
        unique(self.target_ids, "source targets")
        unique(self.requirement_ids, "source requirements")
        plan, call = self.execution.plan, self.invocation
        if (call.scope, call.turn_id, call.plan_digest, call.origin) != (
                plan.scope, plan.turn_id, plan.fingerprint(), "internal"):
            raise ValueError("source request is not an internal plan-bound call")
        if not set(self.target_ids) <= {t.target_id for t in plan.targets}:
            raise ValueError("source targets exceed the plan")
        reqs = {r.requirement_id: r for r in plan.evidence}
        if not set(self.requirement_ids) <= reqs.keys() or any(
                reqs[r].key.target_id not in self.target_ids for r in self.requirement_ids):
            raise ValueError("source obligations exceed their target scope")
        return self


class SourcePageRequest(FrozenValue):
    """Adapter ABI: typed arguments plus scope, idempotency and pagination metadata."""
    schema_id: Literal["nerdush.source-page-request/v1"] = "nerdush.source-page-request/v1"
    invocation: ToolInvocation
    targets: tuple[TargetRef, ...]
    requirements: tuple[EvidenceRequirement, ...]
    deadline_at: Timestamp
    cursor: Text | None = None


class SourceFact(FrozenValue):
    """Explicit adapter projection; it is validated, never inferred from text."""
    key: EvidenceKey
    status: EvidenceStatus
    value: JsonObject | None = None
    observed_at: Timestamp | None = None
    fresh_until: Timestamp | None = None
    problem: Problem | None = None

    @model_validator(mode="after")
    def explicit_claim(self) -> Self:
        if self.status in {"present", "absent_by_state", "not_applicable", "stale", "truncated"}:
            if self.value is None or self.observed_at is None:
                raise ValueError("source claims require typed provenance and an observation time")
        if self.status not in {"present", "absent_by_state", "not_applicable"} and self.problem is None:
            raise ValueError("source gaps require a reason")
        if self.fresh_until is not None and (self.observed_at is None or self.fresh_until < self.observed_at):
            raise ValueError("invalid source freshness interval")
        return self


class SourcePage(FrozenValue):
    schema_id: Literal["nerdush.source-page/v1"] = "nerdush.source-page/v1"
    request_digest: Digest
    status: Literal["ok", "partial", "error"]
    value: JsonObject | None = None
    facts: tuple[SourceFact, ...] = ()
    next_cursor: Text | None = None
    problem: Problem | None = None

    @model_validator(mode="after")
    def truthful_page(self) -> Self:
        unique(tuple(f.key for f in self.facts), "page evidence keys")
        if self.status == "ok" and (self.value is None or self.problem is not None):
            raise ValueError("successful page needs a value and no error")
        if self.status != "ok" and self.problem is None:
            raise ValueError("incomplete page needs an explicit reason")
        if self.value is None and (self.facts or self.next_cursor):
            raise ValueError("page metadata cannot claim nonexistent raw data")
        return self


class CollectionReceipt(FrozenValue):
    schema_id: Literal["nerdush.collection-receipt/v1"] = "nerdush.collection-receipt/v1"
    scope: Scope
    invocation_id: Identifier
    tool_id: Identifier
    input_digest: Digest
    complete: bool
    pages: tuple[ArtifactRef, ...]
    problem: Problem | None = None

    @model_validator(mode="after")
    def retained_pages(self) -> Self:
        if any(p.scope != self.scope for p in self.pages):
            raise ValueError("collection receipt has cross-scope pages")
        if self.complete and (not self.pages or self.problem is not None):
            raise ValueError("complete collection needs successful retained pages")
        if not self.complete and self.problem is None:
            raise ValueError("incomplete collection needs a reason")
        return self


class EvidenceProjection(FrozenValue):
    schema_id: Literal["nerdush.evidence-projection/v1"] = "nerdush.evidence-projection/v1"
    scope: Scope
    requirement_id: Identifier
    key: EvidenceKey
    raw_refs: tuple[ArtifactRef, ...]
    fragments: tuple[JsonObject, ...]
    complete: bool

    @model_validator(mode="after")
    def raw_provenance(self) -> Self:
        if not self.raw_refs or any(r.scope != self.scope for r in self.raw_refs):
            raise ValueError("projection needs scope-bound retained raw evidence")
        return self


class EvidenceIndex(FrozenValue):
    """Discover projections from an execution step without replacing raw provenance."""
    schema_id: Literal["nerdush.evidence-index/v1"] = "nerdush.evidence-index/v1"
    scope: Scope
    collection: ArtifactRef
    projections: tuple[ArtifactRef, ...]
    output: ArtifactRef | None = None

    @model_validator(mode="after")
    def scoped_index(self) -> Self:
        refs = (self.collection, *self.projections, *((self.output,) if self.output else ()))
        if any(r.scope != self.scope for r in refs):
            raise ValueError("evidence index contains cross-scope references")
        return self


class ToolExecutionResult(FrozenValue):
    schema_id: Literal["nerdush.tool-execution-result/v1"] = "nerdush.tool-execution-result/v1"
    request_digest: Digest
    envelope: ToolResult
    value: JsonObject | None = None
    output_ref: ArtifactRef | None = None
    observations: tuple[EvidenceObservation, ...] = ()

    @model_validator(mode="after")
    def retained_output(self) -> Self:
        unique(tuple(o.requirement_id for o in self.observations), "tool evidence")
        if (self.value is None) != (self.output_ref is None):
            raise ValueError("tool values must be retained")
        if self.output_ref is not None and (self.output_ref not in self.envelope.raw_refs or
                self.output_ref.content_digest != self.value.fingerprint() or
                self.output_ref.schema_ref != self.value.schema_ref):
            raise ValueError("tool value differs from its retained payload")
        if self.envelope.status == "ok" and self.value is None:
            raise ValueError("successful tool needs its complete typed value")
        if any(o.raw is not None and o.raw not in self.envelope.raw_refs for o in self.observations):
            raise ValueError("tool observations must refer to its own raw evidence")
        return self


class ArtifactRead(FrozenValue):
    scope: Scope
    reference: ArtifactRef
    offset: NonNegative = 0
    chars: Positive

    @model_validator(mode="after")
    def scoped(self) -> Self:
        if self.scope != self.reference.scope:
            raise ValueError("cross-scope artifact read")
        return self


class ArtifactPart(FrozenValue):
    reference: ArtifactRef
    offset: NonNegative
    text: str
    total_chars: NonNegative
    next_offset: NonNegative | None


class CurrentAuthorityPort(Protocol):
    async def current(self, scope: Scope, actor_id: str) -> PlanningAuthority: ...


class ArtifactReaderPort(Protocol):
    async def read(self, scope: Scope, reference: ArtifactRef) -> JsonObject: ...
    async def read_part(self, request: ArtifactRead) -> ArtifactPart: ...


class RetrievalResult(FrozenValue):
    request_digest: Digest
    knowledge: KnowledgeBundle
    style: tuple[RetrievedStyle, ...] = ()


class PlannedRetrievalPort(Protocol):
    """Stage 11 owner; no implicit retrieval or model calls in the broker."""
    async def retrieve(self, execution: ExecutionRoundRequest, request: RetrievalRequest) -> RetrievalResult: ...
