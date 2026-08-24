from nerdush.config import ToolPrefetchSettings
from nerdush.tool_prefetch import (
    ToolExperienceNeighbor,
    analyze_prefetch_candidates,
    arguments_are_prefetch_safe,
    prefetch_block_reason,
    rank_prefetch_candidates,
)


def _call(name: str, result_chars: int, **arguments):
    return {"name": name, "arguments": arguments, "result_chars": result_chars}


def test_prefetch_uses_semantic_consensus_and_negative_neighbors() -> None:
    settings = ToolPrefetchSettings(
        min_similarity=0.40,
        min_confidence=0.55,
        min_support=1,
        max_tools=6,
        max_estimated_result_chars=12000,
    )
    broad_args = {
        "host": "",
        "hard_state_only": False,
        "unacknowledged_only": False,
        "exclude_downtime": False,
        "limit": 100,
    }
    neighbors = [
        ToolExperienceNeighbor(
            similarity=0.95,
            agent_tools=[
                {
                    "name": "get_problem_services",
                    "arguments": broad_args,
                    "result_chars": 8000,
                }
            ],
        ),
        ToolExperienceNeighbor(
            similarity=0.90,
            agent_tools=[
                {
                    "name": "get_problem_services",
                    "arguments": broad_args,
                    "result_chars": 7600,
                }
            ],
        ),
        ToolExperienceNeighbor(similarity=0.85, agent_tools=[]),
    ]

    selected = rank_prefetch_candidates(neighbors, settings)
    assert [item.name for item in selected] == ["get_problem_services"]
    assert selected[0].support == 2
    assert 0.68 < selected[0].confidence < 0.69
    assert selected[0].estimated_result_chars == 7800


def test_entity_bearing_arguments_are_not_replayed() -> None:
    assert arguments_are_prefetch_safe({"host": "", "limit": 100}) is True
    assert arguments_are_prefetch_safe({"host": "gpu-dm3", "limit": 100}) is False
    assert arguments_are_prefetch_safe({"query": "ceph"}) is False


def test_prefetch_respects_payload_budget() -> None:
    settings = ToolPrefetchSettings(
        min_similarity=0.40,
        min_confidence=0.50,
        min_support=1,
        max_tools=6,
        max_estimated_result_chars=9000,
        max_actual_result_chars=16000,
        max_candidate_result_chars=10000,
    )
    neighbors = [
        ToolExperienceNeighbor(
            similarity=0.95,
            agent_tools=[
                _call(
                    "get_problem_services",
                    8000,
                    host="",
                    hard_state_only=False,
                    unacknowledged_only=False,
                    exclude_downtime=False,
                    limit=100,
                ),
                _call(
                    "get_recent_state_changes",
                    2500,
                    minutes=60,
                    host="",
                    problems_only=True,
                    limit=50,
                ),
            ],
        )
    ]
    selected = rank_prefetch_candidates(neighbors, settings)
    assert len(selected) == 1
    assert selected[0].name == "get_recent_state_changes"


def test_prefetched_only_observations_are_censored_not_negative() -> None:
    settings = ToolPrefetchSettings(
        min_similarity=0.40,
        min_confidence=0.55,
        min_support=1,
    )
    args = {
        "host": "",
        "hard_state_only": False,
        "unacknowledged_only": False,
        "exclude_downtime": False,
        "limit": 100,
    }
    positive = {
        "name": "get_problem_services",
        "arguments": args,
        "result_chars": 8000,
    }
    prefetched = {
        "name": "get_problem_services",
        "arguments": args,
        "result_chars": 8000,
    }
    neighbors = [
        ToolExperienceNeighbor(similarity=0.95, agent_tools=[positive]),
        ToolExperienceNeighbor(
            similarity=0.94,
            agent_tools=[],
            prefetched_tools=[prefetched],
        ),
        ToolExperienceNeighbor(
            similarity=0.93,
            agent_tools=[],
            prefetched_tools=[prefetched],
        ),
    ]

    selected = rank_prefetch_candidates(neighbors, settings)
    assert len(selected) == 1
    assert selected[0].name == "get_problem_services"
    assert selected[0].confidence == 1.0


def test_tool_level_aggregation_chooses_similarity_weighted_argument_mode() -> None:
    settings = ToolPrefetchSettings(
        min_similarity=0.40,
        min_confidence=0.50,
        min_support=1,
        max_tools=6,
        max_estimated_result_chars=12000,
    )
    neighbors = [
        ToolExperienceNeighbor(
            similarity=0.55,
            agent_tools=[
                _call(
                    "get_recent_state_changes",
                    103,
                    minutes=60,
                    host="",
                    problems_only=True,
                    limit=100,
                )
            ],
        ),
        ToolExperienceNeighbor(
            similarity=0.54,
            agent_tools=[
                _call(
                    "get_recent_state_changes",
                    103,
                    minutes=60,
                    host="",
                    problems_only=True,
                    limit=50,
                )
            ],
        ),
        ToolExperienceNeighbor(
            similarity=0.45,
            agent_tools=[
                _call(
                    "get_recent_state_changes",
                    103,
                    minutes=60,
                    host="",
                    problems_only=True,
                    limit=100,
                )
            ],
        ),
    ]

    selected = rank_prefetch_candidates(neighbors, settings)
    assert len(selected) == 1
    assert selected[0].name == "get_recent_state_changes"
    assert selected[0].support == 3
    assert selected[0].arguments["limit"] == 100


def test_observed_multilingual_similarity_range_can_prefetch_full_broad_batch() -> None:
    settings = ToolPrefetchSettings(
        min_similarity=0.40,
        min_confidence=0.55,
        min_support=1,
        max_tools=6,
        max_estimated_result_chars=12000,
    )
    tools = [
        _call(
            "get_problem_hosts",
            2,
            host="",
            hard_state_only=False,
            unacknowledged_only=False,
            exclude_downtime=False,
            limit=100,
        ),
        _call(
            "get_problem_services",
            7630,
            host="",
            hard_state_only=False,
            unacknowledged_only=False,
            exclude_downtime=False,
            limit=100,
        ),
        _call("get_monitoring_summary", 182),
        _call(
            "get_recent_state_changes",
            103,
            minutes=60,
            host="",
            problems_only=True,
            limit=100,
        ),
        _call("get_downtime_problems", 29, host="", limit=100),
    ]
    neighbors = [
        ToolExperienceNeighbor(similarity=0.4175, agent_tools=tools),
        ToolExperienceNeighbor(similarity=0.5478, agent_tools=tools),
        ToolExperienceNeighbor(similarity=0.4506, agent_tools=tools),
    ]

    ranking = analyze_prefetch_candidates(neighbors, settings)
    assert ranking.eligible_count == 3
    assert {item.name for item in ranking.suggestions} == {
        "get_problem_hosts",
        "get_problem_services",
        "get_monitoring_summary",
        "get_recent_state_changes",
        "get_downtime_problems",
    }
    assert sum(item.estimated_result_chars for item in ranking.suggestions) < 12000
    assert all(item["selected"] for item in ranking.candidates)


def test_russian_no_live_policy_persists_across_followup_messages() -> None:
    messages = [
        "Это только проектирование: не запускай инструменты "
        "и не обращайся к live-инфраструктуре.",
        "Теперь опиши правила reconciliation.",
    ]

    assert prefetch_block_reason(messages) == "explicit_user_no_live_policy"


def test_explicit_user_override_clears_no_live_policy() -> None:
    messages = [
        "Design only. Do not use tools.",
        "You may use live tools now.",
    ]

    assert prefetch_block_reason(messages) is None


def test_no_live_policy_is_detected_in_supported_languages() -> None:
    messages = [
        "רק תכנון, בלי כלים.",
        "Solo diseño, no uses herramientas.",
        "Apenas o planejamento, não use ferramentas.",
    ]

    for message in messages:
        assert prefetch_block_reason([message]) == "explicit_user_no_live_policy"
