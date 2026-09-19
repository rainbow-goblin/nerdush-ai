"""Explicit memory wiring and artifact namespace dispatch; no live service startup."""

from dataclasses import dataclass
from pathlib import Path

from nerdush.contracts.base import canonical_json, strict_json
from nerdush.contracts.memory_runtime import MemoryPolicy
from nerdush.memory.service import MemoryService
from nerdush.memory.store import MemoryStore


class MemoryArtifacts:
    """One reader facade. Owner is selected by namespace, never by failure fallback."""
    def __init__(self, memory, evidence):
        self.memory, self.evidence = memory, evidence

    def _owner(self, reference):
        return self.memory if reference.artifact_id.startswith("memory:") else self.evidence

    async def read(self, scope, reference):
        return await self._owner(reference).read(scope, reference)

    async def read_part(self, request):
        return await self._owner(request.reference).read_part(request)

    async def retain(self, request):
        return await self.evidence.retain(request)


@dataclass(frozen=True)
class MemoryServices:
    memory: MemoryService
    artifacts: MemoryArtifacts


def memory_policy(path: Path):
    return MemoryPolicy.model_validate_json(canonical_json(strict_json(path.read_text(encoding="utf-8"))))


def prepare_memory(*, directory: Path, artifacts, policy: MemoryPolicy, clock=None):
    if not directory.is_absolute():
        raise ValueError("memory_directory_must_be_absolute")
    store = MemoryStore(directory / "memory.sqlite3", MemoryPolicy.model_validate(policy))
    memory = MemoryService(store, artifacts=artifacts, **({} if clock is None else {"clock": clock}))
    combined = MemoryArtifacts(memory, artifacts)
    memory.artifacts = combined
    return MemoryServices(memory, combined)
