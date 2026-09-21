"""Fast, literal infrastructure commands exposed through Telegram."""

from .livestatus import LivestatusError
from .rendering import critical_notice

FAST_COMMANDS = frozenset({"live_crit"})


async def fast_command(command, argument, language, domain):
    """Run a registered read-only command without model or memory admission."""
    if command != "live_crit":
        raise ValueError("fast_command_not_registered")
    names = tuple(domain.assets)
    if argument:
        matches = tuple(
            target.canonical_name
            for target in domain.hosts
            if argument
            in (
                target.canonical_name,
                *domain.assets[target.canonical_name].aliases,
            )
        )
        if len(matches) != 1:
            return critical_notice(None, language, problem="target")
        names = matches
    try:
        value = await domain.checkmk.read("critical", names)
    except (LivestatusError, ValueError, OSError, TimeoutError):
        return critical_notice(None, language, problem="source")
    return critical_notice(value, language)
