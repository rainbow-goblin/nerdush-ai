"""Explicit Stage 8 construction. No implicit paths, clients, credentials or startup."""

from dataclasses import dataclass
from pathlib import Path

from nerdush.context.broker import ContextBroker
from nerdush.contracts.acquisition import AcquisitionPolicy
from nerdush.contracts.base import canonical_json, strict_json
from nerdush.evidence.store import SqliteArtifactStore
from nerdush.tools.journal import SqliteOperationJournal
from nerdush.tools.runtime import ToolRuntime


@dataclass(frozen=True, slots=True)
class AcquisitionServices:
    broker: ContextBroker
    tools: ToolRuntime
    artifacts: SqliteArtifactStore
    journal: SqliteOperationJournal


def acquisition_policy(path: Path) -> AcquisitionPolicy:
    return AcquisitionPolicy.model_validate_json(canonical_json(strict_json(path.read_text(encoding="utf-8"))), strict=True)


def prepare_acquisition(catalog, *, directory: Path, authority, policy: AcquisitionPolicy, retrieval=None, clock=None):
    policy = AcquisitionPolicy.model_validate(policy)
    if not directory.is_absolute():
        raise ValueError("acquisition storage requires an explicit absolute directory")
    artifacts = SqliteArtifactStore(directory / "evidence.sqlite3", busy_timeout_ms=policy.sqlite_busy_timeout_ms)
    journal = SqliteOperationJournal(directory / "tool-operations.sqlite3", busy_timeout_ms=policy.sqlite_busy_timeout_ms)
    tools = ToolRuntime(catalog, artifacts=artifacts, journal=journal, authority=authority, policy=policy, clock=clock)
    broker = ContextBroker(catalog, tools=tools, artifacts=artifacts, policy=policy, retrieval=retrieval, clock=clock)
    return AcquisitionServices(broker, tools, artifacts, journal)
