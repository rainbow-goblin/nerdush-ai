"""Data-independent routing intentions; topology2 owns all infrastructure facts."""

from __future__ import annotations

from typing import Any, Literal, get_args

from pydantic import BaseModel, Field, model_validator

RequestType = Literal[
    "conversation",
    "web_search",
    "infrastructure_query",
    "network_diagnostics",
    "incident_investigation",
    "root_cause_analysis",
    "unknown",
]

Complexity = Literal["simple", "investigation", "deep"]

InformationKind = Literal[
    "current_state",
    "state_history",
    "service_health",
    "service_dependencies",
    "network_path",
    "interface_health",
    "logs",
    "configuration",
    "topology_neighborhood",
    "comparison_group",
    "hardware",
    "downtime",
    "dynamic_data",
]


class SemanticPredicate(BaseModel):
    """A field condition, independent of where its values are collected."""

    field: str = Field(min_length=1)
    operator: Literal["exists", "eq", "contains", "gt", "gte", "lt", "lte"]
    value: str | int | float | None = None
    unit: str = ""


class InformationRequest(BaseModel):
    """A model-owned information need, independent of concrete tool names."""

    subject: str = Field(
        default="",
        max_length=512,
        description="What must be learned; this may be descriptive text.",
    )
    information_kind: InformationKind
    target_kind: Literal["auto", "host", "service", "network", "group", "software"] = (
        "auto"
    )
    scope: Literal["auto", "single", "set", "fleet"] = "auto"
    search_query: str = Field(default="", max_length=256)
    reason: str = Field(default="", max_length=2_000)
    target: str = Field(
        default="",
        max_length=512,
        description="Exact host, service, interface, or asset identifier when known.",
    )
    parameters: dict[str, Any] = Field(default_factory=dict)
    predicates: list[SemanticPredicate] = Field(
        default_factory=list,
        max_length=16,
        description="Source-independent field comparisons used to select matching targets.",
    )
    requested_fields: list[str] = Field(
        default_factory=list,
        max_length=32,
        description=(
            "Canonical semantic field IDs from the supplied vocabulary, plus an "
            "unlisted abstract field only when necessary; never collectors or data paths."
        ),
    )
    data_paths: list[str] = Field(
        default_factory=list,
        max_length=32,
        description=(
            "Optional topology2 paths describing this intention. "
            "E0 does not use collection contracts; these compatibility fields are not evidence."
        ),
    )
    priority: int = Field(default=50, ge=0, le=100)

    @model_validator(mode="before")
    @classmethod
    def preserve_scope_qualifier(cls, value):
        """Retain descriptive qualifiers without treating them as cardinality scopes."""
        if not isinstance(value, dict):
            return value
        scope = value.get("scope")
        if isinstance(scope, str) and scope not in get_args(
            cls.model_fields["scope"].annotation
        ):
            parameters = value.get("parameters", {})
            if isinstance(parameters, dict):
                return {
                    **value,
                    "scope": "auto",
                    "parameters": {**parameters, "scope_qualifier": scope},
                }
        return value


class RequestUnderstanding(BaseModel):
    """Structured interpretation produced by the broker's LLM call."""

    request_type: RequestType = "unknown"
    tool_domains: list[Literal["infrastructure", "web"]] = Field(default_factory=list, max_length=2)
    objective: str = Field(default="", max_length=4_000)
    seed_entities: list[str] = Field(default_factory=list, max_length=32)
    primary_entity_kind: Literal[
        "auto", "host", "service", "network", "group", "software"
    ] = "auto"
    time_window: str = Field(default="", max_length=512)
    symptoms: list[str] = Field(default_factory=list, max_length=32)
    assumptions: list[str] = Field(default_factory=list, max_length=32)
    information_needed: list[InformationRequest] = Field(
        default_factory=list, max_length=64
    )
    complexity: Complexity = "simple"
    conversation_level: Literal["E0", "E1", "E2"] = "E0"
    communication: dict[str, str] = Field(default_factory=dict)
    role: str = Field(default="auto", max_length=24)
    style: str = Field(default="auto", max_length=24)
    role_explicit: bool = False
    style_explicit: bool = False
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    explanation: str = Field(default="", max_length=2_000)

    # Check whether investigation.
    @property
    def is_investigation(self) -> bool:
        return self.request_type in {
            "network_diagnostics",
            "incident_investigation",
            "root_cause_analysis",
        }


def normalize_evidence_dependencies(
    understanding: RequestUnderstanding,
) -> RequestUnderstanding:
    """E0 stores intent only; no legacy collector dependencies are added."""
    return understanding
