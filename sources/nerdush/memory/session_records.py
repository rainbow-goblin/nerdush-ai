from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from nerdush.images import ImageReference

MessageRole = Literal["user", "assistant"]


def validate_entity_references(value):
    """Keep original graph generations with exact, technically valid refs."""
    from nerdush.topology2.identity import EntityReference
    if not isinstance(value, dict):
        raise ValueError("entity references require a mapping")
    for token, generation in value.items():
        reference = EntityReference.parse(token)
        if not isinstance(generation, str) or not generation:
            raise ValueError("entity reference requires an observed graph generation")
        if reference.generation is not None and reference.generation != generation:
            raise ValueError("entity reference generation disagrees with observation")
    return dict(value)


class SessionMessageRecord(BaseModel):
    """One immutable message from the append-only session audit trail."""

    model_config = ConfigDict(extra="forbid")

    id: str
    seq: int = Field(ge=1)
    role: MessageRole
    content: str
    created_at: float | None = None
    turn_id: str | None = None
    request_id: str | None = None
    images: list[ImageReference] = Field(default_factory=list)
    entity_references: dict[str, str] = Field(default_factory=dict)
    entity_locators: dict[str, dict[str, str]] = Field(default_factory=dict)

    @field_validator("entity_references")
    @classmethod
    def exact_references(cls, value):
        return validate_entity_references(value)
