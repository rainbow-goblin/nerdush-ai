"""Explicit engine wiring. Inject acquisition services; never start a bot implicitly."""

from pathlib import Path

from nerdush.actions.runtime import ActionRuntime
from nerdush.contracts.base import canonical_json, strict_json
from nerdush.contracts.engines import EnginePolicy
from nerdush.engines.runtime import EngineRuntime


def engine_policy(path: Path) -> EnginePolicy:
    return EnginePolicy.model_validate_json(canonical_json(strict_json(path.read_text(encoding="utf-8"))), strict=True)


def prepare_engines(catalog, *, acquisition, tools, artifacts, policy, clock=None):
    actions = ActionRuntime(catalog, tools=tools, artifacts=artifacts, clock=clock)
    return EngineRuntime(catalog, acquisition=acquisition, actions=actions, policy=policy, clock=clock)
