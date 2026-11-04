"""Large tool results stay complete while the model sees bounded pages."""

import asyncio
import json

from nerdush.agent.tool_execution import execute_tool
from nerdush.config import ToolLoggingSettings
from nerdush.tool_runtime import tool_request_scope


def test_infrastructure_provenance_is_referenced_without_an_arbitrary_size_cutoff():
    from copy import deepcopy
    from types import SimpleNamespace
    from nerdush.agent.infrastructure_delivery import referenced_observation_delivery

    policy = {'observation_delivery': 'reference',
              'observation_reference_instruction': 'Read retained metadata by result_ref.'}
    state = SimpleNamespace(interface_standard=SimpleNamespace(document={'model_delivery': policy}))
    original = {'result_ref': 'topology2:retained', 'rows': [{'count': 2000}],
                'observations': {'schema': 'observations-v1',
                                 'groups': {str(i): {'source': 'livestatus'} for i in range(2000)},
                                 'selection': {'selected_rows': 1, 'evidence_ids': list(map(str, range(2000)))},
                                 'row_overrides': {'0': {'evidence_ids': list(map(str, range(2000)))}}},
                'freshness': {'status': 'fresh', 'by_evidence': {
                    str(i): {'freshness': 'fresh'} for i in range(2000)}}}
    snapshot = deepcopy(original)
    payload, referenced = referenced_observation_delivery(json.dumps(original), state)
    delivered = json.loads(payload)
    assert referenced and delivered['rows'] == original['rows']
    assert delivered['observations']['origin_count'] == 2000
    assert delivered['observations']['reference']['result_ref'] == original['result_ref']
    assert delivered['freshness']['evidence_group_counts'] == {'fresh': 2000}
    assert len(payload) < len(json.dumps(original)) / 20
    assert original == snapshot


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
