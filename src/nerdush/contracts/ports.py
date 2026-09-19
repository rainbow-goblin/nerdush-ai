"""Dependency-inversion interfaces only. No adapters, I/O or orchestration here."""

from __future__ import annotations

from typing import Protocol

from .execution import ExecutionResult, ToolInvocation, ToolResult
from .identity import Scope
from .input import TurnInput
from .intent import IntentResolution
from .linguistics import UDAnalysis
from .memory import MemorySnapshot
from .memory_runtime import CommitContext
from .models import ModelOutput
from .outcome import AnswerDraft, ValidationResult
from .composition import OutcomeValidationRequest, OutcomeValidationResponse
from .persistence import DeliveryState, PersistedTurn, TurnCommit
from .plan import TurnPlan
from .planning import CompiledTurnPlan, PlanningAuthority
from .policy import ModelPolicy
from .prompting import PromptAssembly


class LinguisticPort(Protocol):
    async def analyze(self, turn: TurnInput) -> UDAnalysis: ...


class UnderstandingPort(Protocol):
    async def resolve(self, turn: TurnInput, memory: MemorySnapshot,
                      analysis: UDAnalysis | None) -> IntentResolution: ...


class PlanCompilerPort(Protocol):
    def compile(self, turn: TurnInput, intent: IntentResolution,
                memory: MemorySnapshot, authority: PlanningAuthority) -> CompiledTurnPlan: ...
    # A compiler instance is bound to one immutable catalog and operator policy.
    # No provider SDK, tools or I/O are part of this interface.


class ExecutionPort(Protocol):
    async def execute(self, plan: TurnPlan, memory: MemorySnapshot) -> ExecutionResult: ...


class ModelPort(Protocol):
    async def complete(self, prompt: PromptAssembly, policy: ModelPolicy) -> ModelOutput: ...


class ValidationPort(Protocol):
    async def validate(self, request: OutcomeValidationRequest) -> OutcomeValidationResponse: ...


class MemoryPort(Protocol):
    async def load(self, scope: Scope) -> MemorySnapshot: ...

    async def commit(self, turn: TurnCommit, *, context: CommitContext) -> PersistedTurn: ...
    # Implementations must combine optimistic snapshot checks, idempotent
    # canonical append and outbox writes transactionally. Implemented by memory.


class ToolPort(Protocol):
    async def invoke(self, request: ToolInvocation) -> ToolResult: ...


class DeliveryPort(Protocol):
    async def deliver(self, receipt: PersistedTurn, state: DeliveryState) -> DeliveryState: ...
    # A send timeout remains unknown until the transport can establish its result.
