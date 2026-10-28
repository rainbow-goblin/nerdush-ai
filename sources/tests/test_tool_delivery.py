"""Large tool results stay complete while the model sees bounded pages."""

import asyncio
import json

from nerdush.agent.context_broker import split_evidence_payload
from nerdush.agent.evidence_reading_tool import register_evidence_reading_tools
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


# Regression case: oversized result is read in parts without losing later rows.
def test_oversized_result_is_read_in_parts_without_losing_later_rows() -> None:
    source = {"items": [{"index": index, "value": "data" * 40}
                        for index in range(50)]}

    # Collect the requested value.
    async def collect():
        return await execute_tool(
            "large_inventory", {}, lambda: source, ToolLoggingSettings(enabled=False),
            "json", cache_enabled=False,
        )

    reader = register_evidence_reading_tools(
        tool_logging=ToolLoggingSettings(enabled=False),
        tool_result_encoding="json",
    )[0]
    with tool_request_scope(
        "paged", max_model_tool_calls=50,
        evidence_part_tokens=128, chars_per_token=3.0,
    ) as state:
        state.model_input_available_tokens = 1200
        delivered = json.loads(asyncio.run(collect()))
        entry = next(iter(state.entries.values()))
        assert json.loads(entry.payload) == source
        assert entry.model_result_complete is False
        assert delivered["format"] == "evidence-parts-v1"
        assert delivered["part_count"] > 1
        parts = [item["result"] for item in delivered.get("loaded", [])]
        next_part = int(delivered["next_ref"].rsplit(":", 1)[1])
        while next_part:
            # Each continuation follows a model turn, which resets the batch
            # allowance in ModelCallPipelineMiddleware.
            state.model_input_used_tool_tokens = 0
            page = json.loads(asyncio.run(reader.ainvoke({
                "evidence_refs": entry.evidence_ref,
                "start_part": next_part,
                "max_parts": 4,
            })))
            assert page["loaded"], page
            parts.extend(item["result"] for item in page["loaded"])
            next_part = page["next_part"]
        assert parts == split_evidence_payload(entry.payload, 128, 3.0)
        assert "".join(parts) == entry.payload
        assert json.loads("".join(parts)) == source
        assert len(state.loaded_evidence_part_refs) == delivered["part_count"]
