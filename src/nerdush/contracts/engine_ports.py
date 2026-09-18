"""Explicit seams for Stage 7. Implementations keep their component ownership."""

from collections.abc import Callable
from typing import Protocol

from .base import FrozenValue, JsonObject
from .catalog_resources import HandlerSpec
from .engines import (AcquisitionRequest, AcquisitionResult, ActionRunRequest,
                      ActionRunResult, ActionToolRequest, ActionToolResult, ArtifactWrite)
from .identity import ArtifactRef
from .planning import PlanningCatalogPort


class RegisteredHandlerPort(Protocol):
    spec: HandlerSpec
    implementation: Callable[..., object]


class ExecutionCatalogPort(PlanningCatalogPort, Protocol):
    def lookup(self, category: str, identifier: str) -> FrozenValue: ...
    def handler(self, handler_id: str) -> RegisteredHandlerPort: ...


class AcquisitionPort(Protocol):
    """Acquire the whole requested scope with full raw retention.

    Owns internal fan-out, current authorization, resource lanes and raw evidence
    projection. Return explicit per-step/per-requirement failures. Never route,
    call a model, truncate targets, or satisfy live obligations with knowledge.
    """
    async def acquire(self, request: AcquisitionRequest) -> AcquisitionResult: ...


class ActionToolPort(Protocol):
    """Honor exact scope, deadline, current grants and operation identity.

    Mutations require an atomic approval claim and adapter-level idempotency;
    a graph approval/reference is not a single-use claim. No blind retries on
    timeout/unknown effects. Retain complete typed raw values before returning.
    """
    async def invoke_action_tool(self, request: ActionToolRequest) -> ActionToolResult: ...


class ArtifactSinkPort(Protocol):
    """Retain full payload idempotently; content_digest is payload.fingerprint()."""
    async def retain(self, request: ArtifactWrite) -> ArtifactRef: ...


class ActionRuntimePort(Protocol):
    async def execute(self, request: ActionRunRequest) -> ActionRunResult: ...
