from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .service import AgentService

__all__ = ["AgentService"]


# Produce getattr for the agent's evidence workflow.
def __getattr__(name: str):
    if name == "AgentService":
        from .service import AgentService

        return AgentService
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

