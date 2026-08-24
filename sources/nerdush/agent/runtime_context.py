from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class AgentRuntimeContext:
    tenant_id: str
    user_id: str
    session_id: str
    thread_id: str
    allow_cross_session_memory: bool = False
