"""Explicit graph composition. Does not boot a transport or supply engines."""

from pathlib import Path

from nerdush.contracts.base import canonical_json, strict_json
from nerdush.contracts.lifecycle import LifecyclePolicy
from nerdush.turn.graph import TurnLifecycle


def lifecycle_policy(path: Path) -> LifecyclePolicy:
    return LifecyclePolicy.model_validate_json(canonical_json(strict_json(path.read_text(encoding="utf-8"))), strict=True)


def prepare_turn_lifecycle(ports, *, catalog, planning_policy, policy, checkpointer, **options):
    return TurnLifecycle(ports, catalog=catalog, planning_policy=planning_policy,
                         policy=policy, checkpointer=checkpointer, **options)
