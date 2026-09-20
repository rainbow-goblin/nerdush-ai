"""Explicit engine wiring. Inject acquisition services; never start a bot implicitly."""

from nerdush.actions.runtime import ActionRuntime
from nerdush.engines.runtime import EngineRuntime


def prepare_engines(catalog, *, acquisition, tools, artifacts, policy, clock=None):
    actions = ActionRuntime(catalog, tools=tools, artifacts=artifacts, clock=clock)
    return EngineRuntime(catalog, acquisition=acquisition, actions=actions, policy=policy, clock=clock)
