from __future__ import annotations

from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware

from nerdush.config import ConversationSegmentSettings
from nerdush.context_budget import messages_tokens, tool_schema_tokens


class ModelInputBudgetExceeded(RuntimeError):
    pass


class ModelInputBudgetMiddleware(AgentMiddleware):
    """Validate the budget immediately before every model call in a tool loop."""

    # Initialize ModelInputBudgetMiddleware from the supplied settings and collaborators.
    def __init__(
        self,
        settings: ConversationSegmentSettings,
        tools: list,
        *,
        context_length: int | None = None,
        max_output_tokens: int | None = None,
    ) -> None:
        super().__init__()
        self.settings = settings
        self.context_length = min(
            context_length or settings.context_length,
            settings.model_call_context_cap_tokens,
        )
        self.max_output_tokens = max_output_tokens or settings.max_output_tokens
        self.schema_tokens = tool_schema_tokens(
            tools, chars_per_token=settings.chars_per_token
        )

    # Produce remaining tokens for the agent's evidence workflow.
    def remaining_tokens(self, messages: list) -> int:
        # The state already contains all system/dynamic/catalog messages. Tool
        # schemas are provider metadata and therefore reserved separately.
        input_limit = (
            self.context_length
            - self.schema_tokens
            - self.max_output_tokens
            - self.settings.safety_margin_tokens
        )
        used = messages_tokens(
            messages,
            chars_per_token=self.settings.chars_per_token,
            per_message_overhead_tokens=self.settings.per_message_overhead_tokens,
        )
        return input_limit - used

    # Check messages.
    def check_messages(self, messages: list) -> None:
        if self.remaining_tokens(messages) < 0:
            raise ModelInputBudgetExceeded(
                "tool exchange exceeded the reserved model input budget; "
                "the exchange was not split or partially persisted"
            )

    # Check the requested value.
    def _check(self, state: AgentState) -> None:
        self.check_messages(state["messages"])

    # Produce before model for the agent's evidence workflow.
    def before_model(self, state: AgentState, runtime) -> dict | None:
        self._check(state)
        return None

    # Produce abefore model for the agent's evidence workflow.
    async def abefore_model(self, state: AgentState, runtime) -> dict | None:
        self._check(state)
        return None
