from __future__ import annotations

from typing import Annotated, Any, TypedDict

from langgraph.channels import UntrackedValue
from langgraph.graph.message import add_messages


class EvidenceRecord(TypedDict):
    """Content-free reference to request-local live evidence."""

    evidence_id: str
    evidence_ref: str
    source: str
    tool: str
    normalized_arguments: dict[str, Any]
    target: str
    collected_at: float
    fresh_until: float
    status: str
    payload_hash: str
    origin: str
    visibility: str


class DurableConversationState(TypedDict):
    """The only state allowed to survive a LangGraph checkpoint."""

    messages: Annotated[list, add_messages]
    context: dict


class RequestLocalState(TypedDict):
    """Execution envelope and scratch data that must never be checkpointed."""

    request_id: Annotated[str, UntrackedValue(str)]
    thread_id: Annotated[str, UntrackedValue(str)]
    user_text: Annotated[str, UntrackedValue(str)]
    routing_text: Annotated[str, UntrackedValue(str)]
    request_fingerprint: Annotated[str, UntrackedValue(str)]
    user_received_at: Annotated[float, UntrackedValue(float)]
    prefetch_context: Annotated[str, UntrackedValue(str)]
    catalog_context: Annotated[str, UntrackedValue(str)]
    retrieval_context: Annotated[str, UntrackedValue(str)]
    detected_language: Annotated[str, UntrackedValue(str)]
    language_confidence: Annotated[float | None, UntrackedValue(lambda: None)]
    requested_delegation_level: Annotated[str, UntrackedValue(str)]
    delegation_evidence_required: Annotated[bool, UntrackedValue(bool)]
    route_decision: Annotated[dict, UntrackedValue(dict)]
    route_plan: Annotated[list[dict], UntrackedValue(list)]
    request_understanding: Annotated[dict, UntrackedValue(dict)]
    context_plan: Annotated[dict, UntrackedValue(dict)]
    context_manifest: Annotated[dict, UntrackedValue(dict)]
    loaded_context_refs: Annotated[list[str], UntrackedValue(list)]
    pending_context_refs: Annotated[list[str], UntrackedValue(list)]
    complete_evidence_required: Annotated[bool, UntrackedValue(bool)]
    context_window_notice: Annotated[str, UntrackedValue(str)]
    investigation_workspace: Annotated[dict, UntrackedValue(dict)]
    action_execution: Annotated[dict, UntrackedValue(dict)]
    resolved_target: Annotated[dict, UntrackedValue(dict)]
    evidence_bundle: Annotated[dict, UntrackedValue(dict)]
    response_plan: Annotated[dict, UntrackedValue(dict)]
    prepared_messages: Annotated[list, UntrackedValue(list)]
    segment_rolled_over: Annotated[bool, UntrackedValue(bool)]
    dynamic_context: Annotated[str, UntrackedValue(str)]
    evidence_records: Annotated[list[EvidenceRecord], UntrackedValue(list)]
    validation: Annotated[dict, UntrackedValue(dict)]
    validation_repair_attempts: Annotated[int, UntrackedValue(int)]
    tool_envelopes_closed: Annotated[bool, UntrackedValue(bool)]
    answer: Annotated[str, UntrackedValue(str)]


class AgentState(DurableConversationState, RequestLocalState):
    """Durable conversation plus request-local orchestration state."""
