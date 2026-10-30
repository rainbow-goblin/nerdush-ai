"""Large tool results stay complete while the model sees bounded pages."""

import asyncio
import json

from nerdush.agent.tool_execution import execute_tool
from nerdush.config import ToolLoggingSettings
from nerdush.tool_runtime import tool_request_scope


# Regression case: complete result is returned when the model has room.
def test_complete_result_is_returned_when_the_model_has_room() -> None:
    source = {"items": [{"index": index} for index in range(40)]}

    # Set up the test scenario for exercise.
    async def exercise():
        return await execute_tool(
            "large_inventory", {}, lambda: source, ToolLoggingSettings(enabled=False),
            "json", cache_enabled=False,
        )

    with tool_request_scope("fit") as state:
        state.model_input_available_tokens = 10_000
        returned = asyncio.run(exercise())
        entry = next(iter(state.entries.values()))
        assert json.loads(returned) == source
        assert entry.payload == returned
        assert entry.model_result_complete is True
