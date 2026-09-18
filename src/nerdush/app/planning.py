"""Explicit V2 planning composition; no graph, live adapters or startup switch."""

from pathlib import Path

from nerdush.contracts.base import canonical_json, strict_json
from nerdush.contracts.planning import PlanningPolicy
from nerdush.planning.compiler import PlanCompiler


def planning_policy(path: Path) -> PlanningPolicy:
    value = strict_json(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("schema_id") != "nerdush.planning-policy/v1":
        raise ValueError("planning_policy_schema_not_supported")
    return PlanningPolicy.model_validate_json(canonical_json(value), strict=True)


def prepare_plan_compiler(catalog, policy: PlanningPolicy) -> PlanCompiler:
    return PlanCompiler(catalog, policy)
