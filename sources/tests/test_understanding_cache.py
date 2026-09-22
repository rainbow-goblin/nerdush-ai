import pytest

from nerdush.agent.context_broker import InformationRequest, RequestUnderstanding
from nerdush.agent.understanding_cache import (
    UnderstandingCacheCandidate,
    _vector_to_hash_value,
    normalized_embedding_text,
    rebind_understanding,
    select_understanding_cache_hit,
    understanding_is_cacheable,
)


def _understanding(host: str, *, kind: str = "service_health") -> RequestUnderstanding:
    return RequestUnderstanding(
        request_type="infrastructure_query",
        objective=f"Show problems on {host}",
        seed_entities=[host],
        information_needed=[
            InformationRequest(
                subject=f"Problems on {host}",
                target=host,
                information_kind=kind,
                data_paths=["system.summary"],
                priority=90,
            )
        ],
        confidence=0.97,
        explanation=f"Inspect {host}",
    )


def test_vector_is_encoded_as_float32_bytes_for_redis_hash() -> None:
    payload = _vector_to_hash_value(
        [0.25, -0.5, 1.0], expected_dimensions=3
    )

    assert isinstance(payload, bytes)
    assert len(payload) == 3 * 4


def test_vector_dimension_mismatch_is_rejected_before_redis_write() -> None:
    with pytest.raises(
        ValueError, match=r"expected 3, got 2"
    ):
        _vector_to_hash_value([0.25, -0.5], expected_dimensions=3)


def test_embedding_text_replaces_current_host_with_asset_placeholder() -> None:
    first = normalized_embedding_text(
        "Покажи проблемы node1",
        language="ru",
        entity_mentions=["node1"],
    )
    second = normalized_embedding_text(
        "Покажи проблемы node2",
        language="ru",
        entity_mentions=["node2"],
    )

    assert first == second
    assert "node1" not in first
    assert "node2" not in second
    assert "<asset>" in first


def test_cached_intent_is_rebound_to_another_host() -> None:
    rebound = rebind_understanding(
        _understanding("node1"),
        "Покажи проблемы node2",
        current_entities=["node2"],
        similarity=0.98,
    )

    assert rebound is not None
    assert rebound.objective == "Покажи проблемы node2"
    assert rebound.seed_entities == ["node2"]
    assert rebound.information_needed[0].target == "node2"
    assert rebound.information_needed[0].subject == "Problems on node2"
    assert "node1" not in rebound.model_dump_json()


def test_single_host_template_expands_to_all_current_hosts() -> None:
    rebound = rebind_understanding(
        _understanding("node1"),
        "Сравни проблемы node2 и node3",
        current_entities=["node2", "node3"],
        similarity=0.97,
    )

    assert rebound is not None
    assert rebound.seed_entities == ["node2", "node3"]
    assert [item.target for item in rebound.information_needed] == [
        "node2",
        "node3",
    ]


def test_nearby_templates_for_different_hosts_are_not_ambiguous() -> None:
    candidates = [
        UnderstandingCacheCandidate(
            cache_id="one",
            redis_key="cache:one",
            query_text="problems node1",
            understanding=_understanding("node1"),
            similarity=0.98,
        ),
        UnderstandingCacheCandidate(
            cache_id="two",
            redis_key="cache:two",
            query_text="problems node2",
            understanding=_understanding("node2"),
            similarity=0.97,
        ),
    ]

    hit = select_understanding_cache_hit(
        candidates,
        similarity_threshold=0.94,
        ambiguity_margin=0.02,
    )

    assert hit is not None
    assert hit.cache_id == "one"


def test_nearby_templates_with_different_intents_go_to_llm() -> None:
    candidates = [
        UnderstandingCacheCandidate(
            cache_id="health",
            redis_key="cache:health",
            query_text="problems node1",
            understanding=_understanding("node1", kind="service_health"),
            similarity=0.98,
        ),
        UnderstandingCacheCandidate(
            cache_id="logs",
            redis_key="cache:logs",
            query_text="logs node2",
            understanding=_understanding("node2", kind="logs"),
            similarity=0.97,
        ),
    ]

    assert (
        select_understanding_cache_hit(
            candidates,
            similarity_threshold=0.94,
            ambiguity_margin=0.02,
        )
        is None
    )


def test_cached_time_window_never_leaks_when_current_time_is_unresolved() -> None:
    cached = _understanding("node1")
    cached.time_window = "today"

    assert (
        rebind_understanding(
            cached,
            "Покажи проблемы node2",
            current_entities=["node2"],
            similarity=0.99,
        )
        is None
    )


def test_unknown_understanding_does_not_train_the_cache() -> None:
    assert not understanding_is_cacheable(
        RequestUnderstanding(
            request_type="unknown",
            objective="ambiguous",
            confidence=1.0,
        ),
        min_confidence=0.80,
    )
