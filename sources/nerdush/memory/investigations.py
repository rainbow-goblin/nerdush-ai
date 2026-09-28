"""Durable working state for multi-pass incident investigations.

This store deliberately persists structure and evidence references, not raw tool
payloads. Raw request-local evidence keeps its existing visibility and redaction
rules; a later turn may refresh a referenced observation when it is needed again.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class InvestigationPass(BaseModel):
    index: int = Field(ge=1)
    created_at: float
    loaded_refs: list[str] = Field(default_factory=list)
    pending_refs: list[str] = Field(default_factory=list)
    evidence_tokens: int = Field(default=0, ge=0)
    window_tokens: int = Field(default=0, ge=0)


class InvestigationWorkspace(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    schema_version: Literal["investigation-workspace/v1"] = Field(
        default="investigation-workspace/v1", alias="schema"
    )
    investigation_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    thread_ref: str
    status: Literal["active", "complete", "paused"] = "active"
    request_type: str
    objective: str
    original_request: str
    entities: list[str] = Field(default_factory=list)
    symptoms: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    findings: list[dict[str, Any]] = Field(default_factory=list)
    hypotheses: list[dict[str, Any]] = Field(default_factory=list)
    assessments: list[dict[str, Any]] = Field(default_factory=list)
    evidence_manifest: list[dict[str, Any]] = Field(default_factory=list)
    context_passes: list[InvestigationPass] = Field(default_factory=list)
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)

    def prompt_context(self) -> str:
        """Return bounded working structure; raw evidence is loaded separately."""

        payload = {
            "investigation_id": self.investigation_id,
            "status": self.status,
            "request_type": self.request_type,
            "objective": self.objective,
            "entities": self.entities,
            "symptoms": self.symptoms,
            "assumptions": self.assumptions,
            "findings": self.findings[-32:],
            "hypotheses": self.hypotheses[-32:],
            "assessments": self.assessments[-8:],
            "context_passes": [item.model_dump() for item in self.context_passes[-16:]],
        }
        return "INVESTIGATION WORKSPACE\n" + json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), default=str
        )


class InvestigationWorkspaceRepository:
    """Redis-backed active workspace keyed by an opaque thread digest."""

    # Initialize InvestigationWorkspaceRepository from the supplied settings and
    # collaborators.
    def __init__(self, redis, *, ttl_seconds: int = 604_800) -> None:
        self.redis = redis
        self.ttl_seconds = max(3_600, int(ttl_seconds))

    # Produce thread ref for conversation persistence.
    @staticmethod
    def thread_ref(thread_id: str) -> str:
        return hashlib.sha256(str(thread_id).encode("utf-8")).hexdigest()

    # Produce key for conversation persistence.
    def _key(self, thread_id: str) -> str:
        return f"nerdush:investigation-workspace:v1:{self.thread_ref(thread_id)}"

    # Load the requested value.
    async def load(self, thread_id: str) -> InvestigationWorkspace | None:
        raw = await self.redis.get(self._key(thread_id))
        if not raw:
            return None
        try:
            return InvestigationWorkspace.model_validate_json(raw)
        except (TypeError, ValueError):
            return None

    # Save the requested value.
    async def save(
        self, thread_id: str, workspace: InvestigationWorkspace
    ) -> InvestigationWorkspace:
        workspace.updated_at = time.time()
        await self.redis.set(
            self._key(thread_id),
            workspace.model_dump_json(by_alias=True),
            ex=self.ttl_seconds,
        )
        return workspace

    # Start or continue.
    async def start_or_continue(
        self,
        thread_id: str,
        *,
        request_type: str,
        objective: str,
        original_request: str,
        entities: list[str],
        symptoms: list[str],
        assumptions: list[str],
    ) -> InvestigationWorkspace:
        workspace = await self.load(thread_id)
        if workspace is None or workspace.status == "complete":
            workspace = InvestigationWorkspace(
                thread_ref=self.thread_ref(thread_id),
                request_type=request_type,
                objective=objective,
                original_request=original_request,
                entities=list(dict.fromkeys(entities)),
                symptoms=list(dict.fromkeys(symptoms)),
                assumptions=list(dict.fromkeys(assumptions)),
            )
        else:
            workspace.request_type = request_type
            workspace.objective = objective or workspace.objective
            workspace.entities = list(dict.fromkeys([*workspace.entities, *entities]))
            workspace.symptoms = list(dict.fromkeys([*workspace.symptoms, *symptoms]))
            workspace.assumptions = list(
                dict.fromkeys([*workspace.assumptions, *assumptions])
            )
            workspace.status = "active"
        return await self.save(thread_id, workspace)

    # Record context pass.
    async def record_context_pass(
        self,
        thread_id: str,
        *,
        evidence_manifest: list[dict[str, Any]],
        loaded_refs: list[str],
        pending_refs: list[str],
        evidence_tokens: int,
        window_tokens: int,
    ) -> InvestigationWorkspace | None:
        workspace = await self.load(thread_id)
        if workspace is None:
            return None
        workspace.evidence_manifest = evidence_manifest
        workspace.context_passes.append(
            InvestigationPass(
                index=len(workspace.context_passes) + 1,
                created_at=time.time(),
                loaded_refs=loaded_refs,
                pending_refs=pending_refs,
                evidence_tokens=evidence_tokens,
                window_tokens=window_tokens,
            )
        )
        return await self.save(thread_id, workspace)

    # Produce complete for conversation persistence.
    async def complete(self, thread_id: str) -> None:
        workspace = await self.load(thread_id)
        if workspace is None:
            return
        workspace.status = "complete"
        await self.save(thread_id, workspace)

    # Record assessment.
    async def record_assessment(
        self,
        thread_id: str,
        *,
        answer: str,
        evidence_refs: list[str],
        pending_refs: list[str],
    ) -> InvestigationWorkspace | None:
        workspace = await self.load(thread_id)
        if workspace is None:
            return None
        workspace.assessments.append(
            {
                "created_at": time.time(),
                "answer": str(answer)[:16_000],
                "evidence_refs": list(dict.fromkeys(evidence_refs))[:128],
                "pending_refs": list(dict.fromkeys(pending_refs))[:128],
                "coverage_complete": not pending_refs,
            }
        )
        workspace.assessments = workspace.assessments[-16:]
        return await self.save(thread_id, workspace)
