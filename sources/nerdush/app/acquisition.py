"""Explicit Stage 8 construction. No implicit paths, clients, credentials or startup."""

from dataclasses import dataclass
from nerdush.context.broker import ContextBroker
from nerdush.contracts.acquisition import AcquisitionPolicy
from nerdush.evidence.store import RedisArtifactStore
from nerdush.tools.journal import RedisOperationJournal
from nerdush.tools.runtime import ToolRuntime


@dataclass(frozen=True, slots=True)
class AcquisitionServices:
    broker: ContextBroker
    tools: ToolRuntime
    artifacts: RedisArtifactStore
    journal: RedisOperationJournal


def prepare_acquisition(catalog, *, storage, authority, policy: AcquisitionPolicy, retrieval=None, clock=None):
    policy = AcquisitionPolicy.model_validate(policy)
    artifacts = RedisArtifactStore(storage.child("evidence"))
    journal = RedisOperationJournal(storage.child("tools"))
    tools = ToolRuntime(catalog, artifacts=artifacts, journal=journal, authority=authority, policy=policy, clock=clock)
    broker = ContextBroker(catalog, tools=tools, artifacts=artifacts, policy=policy, retrieval=retrieval, clock=clock)
    return AcquisitionServices(broker, tools, artifacts, journal)
