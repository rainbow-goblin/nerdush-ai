from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

MessageRole = Literal["user", "assistant"]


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
