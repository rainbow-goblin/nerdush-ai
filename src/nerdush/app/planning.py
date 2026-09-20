"""Explicit V2 planning composition; no graph, live adapters or startup switch."""

from nerdush.contracts.planning import PlanningPolicy
from nerdush.planning.compiler import PlanCompiler


def prepare_plan_compiler(catalog, policy: PlanningPolicy) -> PlanCompiler:
    return PlanCompiler(catalog, policy)
