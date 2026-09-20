"""Explicit graph composition. Does not boot a transport or supply engines."""

from nerdush.turn.graph import TurnLifecycle


def prepare_turn_lifecycle(ports, *, catalog, planning_policy, policy, checkpointer, **options):
    return TurnLifecycle(ports, catalog=catalog, planning_policy=planning_policy,
                         policy=policy, checkpointer=checkpointer, **options)
