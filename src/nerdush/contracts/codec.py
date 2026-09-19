"""Closed, versioned wire dispatch with deterministic JSON and schema fingerprints."""

from __future__ import annotations

from .base import FrozenValue, canonical_json, digest, strict_json
from .acquisition import (AcquisitionPolicy, CollectionReceipt, EvidenceIndex, EvidenceProjection, SourcePage,
                          SourcePageRequest, ToolExecutionRequest, ToolExecutionResult)
from .catalog import RuntimeCatalogSnapshot
from .context import ContextBundle
from .composition import (CompositionPolicy, AnswerMaterial, AnswerDocument, SemanticReview, ModelTask,
                          ModelRun, CompositionReceipt, OutcomeValidationRequest, OutcomeValidationResponse)
from .evidence import EvidenceBundle
from .engines import (AcquisitionRequest, AcquisitionResult, ActionReceipt, ActionRunRequest,
                      ActionRunResult, ActionToolRequest, ActionToolResult, ArtifactWrite, EnginePolicy)
from .execution import ExecutionResult, ToolInvocation, ToolResult
from .input import TurnInput
from .intent import IntentResolution
from .linguistics import UDAnalysis
from .lifecycle import (ApprovalRequest, CompositionRequest, CompositionResult, ExecutionRoundRequest,
                        ExecutionRoundResult, LifecyclePolicy, TurnRequest, TurnResume, TurnState)
from .memory import MemorySnapshot
from .memory_runtime import (MemoryPolicy, MemoryRecord, MemoryDynamics, MemoryCatalog, ConversationArchive, ArchivePassport, SegmentBudget, MemoryJob)
from .cache import CacheObservation, CacheReport
from .knowledge import (KnowledgeRuntimePolicy, KnowledgeDocument, KnowledgeQuery, IndexedDocument,
                        KnowledgeSearchRequest, KnowledgePassage, KnowledgeSearchResult)
from .models import ModelOutput
from .transport import TelegramPolicy, TelegramMessage, TransportAdmission
from .outcome import AnswerDraft, ValidatedOutcome, ValidationResult
from .persistence import ApprovalGrant, DeliveryState, PersistedTurn, TurnCommit
from .plan import TurnPlan
from .planning import CompiledTurnPlan, PlanningAuthority, PlanningPolicy
from .prompting import PromptAssembly
from .runtime_catalog import RuntimeCatalogManifest
from .understanding import AdaptiveMeaning, CompiledUnderstandingCatalog

CONTRACT_TYPES = (
    TurnInput, UDAnalysis, IntentResolution, RuntimeCatalogSnapshot, TurnPlan,
    EvidenceBundle, MemorySnapshot, ContextBundle, ExecutionResult, PromptAssembly,
    AnswerDraft, ValidationResult, ValidatedOutcome, TurnCommit, PersistedTurn,
    DeliveryState, ApprovalGrant, ToolInvocation, ToolResult, ModelOutput, RuntimeCatalogManifest,
    AdaptiveMeaning, CompiledUnderstandingCatalog,
    CompiledTurnPlan, PlanningAuthority, PlanningPolicy,
    LifecyclePolicy, TurnRequest, ExecutionRoundRequest, ExecutionRoundResult,
    CompositionRequest, CompositionResult, ApprovalRequest, TurnResume, TurnState,
    EnginePolicy, AcquisitionRequest, AcquisitionResult, ArtifactWrite, ActionRunRequest,
    ActionToolRequest, ActionToolResult, ActionReceipt, ActionRunResult,
    AcquisitionPolicy, CollectionReceipt, EvidenceIndex, EvidenceProjection, SourcePage,
    SourcePageRequest, ToolExecutionRequest, ToolExecutionResult,
    CompositionPolicy, AnswerMaterial, AnswerDocument, SemanticReview, ModelTask, ModelRun,
    CompositionReceipt, OutcomeValidationRequest, OutcomeValidationResponse,
    MemoryPolicy, MemoryRecord, MemoryDynamics, MemoryCatalog, ConversationArchive, ArchivePassport, SegmentBudget, MemoryJob,
    CacheObservation, CacheReport,
    KnowledgeRuntimePolicy, KnowledgeDocument, KnowledgeQuery, IndexedDocument,
    KnowledgeSearchRequest, KnowledgePassage, KnowledgeSearchResult,
    TelegramPolicy, TelegramMessage, TransportAdmission,
)


def schema_id(contract_type: type[FrozenValue]) -> str:
    return contract_type.model_fields["schema_id"].default


def decode(text: str) -> FrozenValue:
    value = strict_json(text)
    if not isinstance(value, dict) or not isinstance(value.get("schema_id"), str):
        raise ValueError("wire contract needs an explicit schema_id")
    selected = next((kind for kind in CONTRACT_TYPES if schema_id(kind) == value["schema_id"]), None)
    if selected is None:
        raise ValueError(f"unsupported schema: {value['schema_id']}")
    # The JSON path accepts JSON arrays/timestamps while still enforcing strict
    # numbers, booleans and object fields. Duplicate keys were rejected above.
    return selected.model_validate_json(canonical_json(value), strict=True)


def encode(value: FrozenValue) -> str:
    if type(value) not in CONTRACT_TYPES:
        raise ValueError("only registered phase contracts can cross the wire")
    text = value.canonical_json()
    # Defense against accidentally bypassed validation, not a Python sandbox.
    validated = decode(text)
    return validated.canonical_json()


def schema_document(contract_type: type[FrozenValue]) -> dict:
    if contract_type not in CONTRACT_TYPES:
        raise ValueError("unregistered contract schema")
    return {"$schema": "https://json-schema.org/draft/2020-12/schema",
            "$id": schema_id(contract_type), **contract_type.model_json_schema()}


def schema_fingerprints() -> dict[str, str]:
    return {schema_id(kind): digest(schema_document(kind)) for kind in CONTRACT_TYPES}
