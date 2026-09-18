"""Stage 6 injection points. Implementations belong to their respective owners."""

from typing import Protocol

from .input import TurnInput
from .intent import IntentResolution
from .lifecycle import CompositionRequest, CompositionResult, ExecutionRoundRequest, ExecutionRoundResult
from .memory import MemorySnapshot
from .understanding import ExplicitUnderstanding, UnderstandingResult


class TurnUnderstandingPort(Protocol):
    async def understand(self, turn: TurnInput, memory: MemorySnapshot, *,
                         prior_intent: IntentResolution | None = None,
                         explicit: ExplicitUnderstanding | None = None) -> UnderstandingResult: ...


class RoundExecutionPort(Protocol):
    """Honor deadline/remaining model budgets; key effects by operation_key.

    Additional rounds collect ONLY additional_step_ids and merge results without
    re-executing completed actions. Tools must recheck current permissions and
    atomically claim mutation approval; graph approval is not such a claim.
    """

    async def execute_round(self, request: ExecutionRoundRequest) -> ExecutionRoundResult: ...


class CompositionPort(Protocol):
    """Deterministic rendering or plan-authorized model composition, never routing."""

    async def compose(self, request: CompositionRequest) -> CompositionResult: ...
