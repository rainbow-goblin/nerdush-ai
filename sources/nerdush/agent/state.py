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
    """The E0 execution envelope; payloads are never checkpointed."""
    request_id: Annotated[str, UntrackedValue(str)]
    thread_id: Annotated[str, UntrackedValue(str)]
    images: Annotated[list, UntrackedValue(list)]
    user_text: Annotated[str, UntrackedValue(str)]
    routing_text: Annotated[str, UntrackedValue(str)]
    request_fingerprint: Annotated[str, UntrackedValue(str)]
    user_received_at: Annotated[float, UntrackedValue(float)]
    request_origin: Annotated[dict, UntrackedValue(dict)]
    detected_language: Annotated[str, UntrackedValue(str)]
    language_confidence: Annotated[float | None, UntrackedValue(lambda: None)]
    route_decision: Annotated[dict, UntrackedValue(dict)]
    route_plan: Annotated[list[dict], UntrackedValue(list)]
    persona_preferences: Annotated[dict, UntrackedValue(dict)]
    user_context: Annotated[dict, UntrackedValue(dict)]
    rendered_answer: Annotated[str, UntrackedValue(str)]
    response_plan: Annotated[dict, UntrackedValue(dict)]
    prepared_messages: Annotated[list, UntrackedValue(list)]
    segment_rolled_over: Annotated[bool, UntrackedValue(bool)]
    draft: Annotated[dict, UntrackedValue(dict)]
    answer: Annotated[str, UntrackedValue(str)]


class AgentState(DurableConversationState, RequestLocalState):
    """Durable conversation plus request-local E0 state."""
