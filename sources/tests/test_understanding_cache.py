import pytest
from nerdush.agent.context_broker import (
    InformationRequest,
    RequestUnderstanding,
    understanding_prompt_context,
    understanding_prompt_history,
    understanding_prompt_request,
)
from nerdush.agent.understanding_cache import (
    UnderstandingCacheCandidate,
    UnderstandingSemanticCache,
    _vector_to_hash_value,
    conversation_context_digest,
    normalized_embedding_text,
    rebind_understanding,
    select_understanding_cache_hit,
    understanding_is_cacheable,
    validate_understanding_record,
)
from nerdush.config import UnderstandingSemanticCacheSettings
from nerdush.models.embeddings import EmbeddingDescriptor


class _ValidationRedis:
    # Initialize _ValidationRedis from the supplied settings and collaborators.
    def __init__(self, key: str, record: dict[str, object]) -> None:
        self.key = key
        self.record = record

    # Scan iter.
    async def scan_iter(self, *, match: str, count: int):
        assert self.key.startswith(match.removesuffix("*"))
        assert count > 0
        yield self.key

    # Set up the test scenario for hgetall.
    async def hgetall(self, key: str) -> dict[str, object]:
        assert key == self.key
        return dict(self.record)

    # Set up the test scenario for hset.
    async def hset(self, key: str, *, mapping: dict[str, object]) -> None:
        assert key == self.key
        self.record.update({name: str(value) for name, value in mapping.items()})


class _ValidationEmbeddings:
    # Set up the test scenario for descriptor.
    def descriptor(self, *, route_name: str) -> EmbeddingDescriptor:
        assert route_name == "knowledge"
        return EmbeddingDescriptor(
            profile_name="embedding",
            provider="test",
            model="embedding",
            dimensions=3,
            index_version=1,
        )


# Set up the test scenario for understanding.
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


# Regression case: vector is encoded as float32 bytes for redis hash.
def test_vector_is_encoded_as_float32_bytes_for_redis_hash() -> None:
    payload = _vector_to_hash_value(
        [0.25, -0.5, 1.0], expected_dimensions=3
    )

    assert isinstance(payload, bytes)
    assert len(payload) == 3 * 4


# Regression case: semantic catalog hash versions understanding cache.
def test_semantic_catalog_hash_versions_understanding_cache() -> None:
    settings = UnderstandingSemanticCacheSettings(catalog_version="tool-catalog-v1")
    first = UnderstandingSemanticCache(
        object(), _ValidationEmbeddings(), settings, semantic_catalog_hash="a" * 64
    )
    second = UnderstandingSemanticCache(
        object(), _ValidationEmbeddings(), settings, semantic_catalog_hash="b" * 64
    )

    assert first.catalog_version == "tool-catalog-v1+semantic:" + "a" * 16
    assert first.catalog_version != second.catalog_version


# Regression case: vector dimension mismatch is rejected before redis write.
def test_vector_dimension_mismatch_is_rejected_before_redis_write() -> None:
    with pytest.raises(
        ValueError, match=r"expected 3, got 2"
    ):
        _vector_to_hash_value([0.25, -0.5], expected_dimensions=3)


# Regression case: embedding text replaces current host with asset placeholder.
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


# Regression case: embedding text includes compact understand context.
def test_embedding_text_includes_compact_understand_context() -> None:
    value = normalized_embedding_text(
        "А на нём?",
        language="ru",
        conversation_context=[
            {
                "request_type": "infrastructure_query",
                "objective": "Show node3",
                "seed_entities": ["node3"],
            }
        ],
        context_entries=4,
    )

    assert "conversation_context:" in value
    assert "node3" in value


# Regression case: context digest changes with understood entity.
def test_context_digest_changes_with_understood_entity() -> None:
    first = conversation_context_digest(
        [{"seed_entities": ["node1"]}],
        max_entries=4,
    )
    second = conversation_context_digest(
        [{"seed_entities": ["node2"]}],
        max_entries=4,
    )

    assert first != second


# Regression case: context prompt is append only and request suffix stays local.
def test_context_prompt_is_append_only_and_request_suffix_stays_local() -> None:
    first = understanding_prompt_context([{"objective": "Show node1"}])
    second = understanding_prompt_context(
        [{"objective": "Show node1"}, {"objective": "Show node2"}]
    )
    request = understanding_prompt_request("And this one?", language="en")

    assert second.startswith(first)
    assert "Show node1" not in request

    history = understanding_prompt_history(
        [
            {
                "request_prompt": request,
                "understanding_json": '{"request_type":"conversation"}',
            }
        ]
    )
    assert history[0]["content"] == request


# Regression case: background validation tags valid contextual record.
def test_background_validation_tags_valid_contextual_record() -> None:
    result = validate_understanding_record(
        _understanding("node1"),
        min_confidence=0.80,
        contextual=True,
        context_digest="abc123",
    )

    assert result.status == "validated"
    assert "context_bound" in result.tags
    assert "information_present" in result.tags


# Regression case: background validation rejects context without digest.
def test_background_validation_rejects_context_without_digest() -> None:
    result = validate_understanding_record(
        _understanding("node1"),
        min_confidence=0.80,
        contextual=True,
        context_digest="",
    )

    assert result.status == "rejected"
    assert "context_missing" in result.tags


# Regression case: background validator promotes candidate and adds tags.
@pytest.mark.asyncio
async def test_background_validator_promotes_candidate_and_adds_tags() -> None:
    settings = UnderstandingSemanticCacheSettings(
        prompt_version="understand-v2",
        catalog_version="tool-catalog-v1",
    )
    descriptor = _ValidationEmbeddings().descriptor(route_name="knowledge")
    key = (
        f"nerdush:{settings.key_namespace}:{settings.schema_version}:"
        f"{descriptor.index_suffix}:candidate"
    )
    redis = _ValidationRedis(
        key,
        {
            "status": "candidate",
            "prompt_version": settings.prompt_version,
            "catalog_version": settings.catalog_version,
            "contextual": "true",
            "context_digest": "abc123",
            "understanding_json": _understanding("node1").model_dump_json(),
            "last_validated_at": "0",
            "vector": _vector_to_hash_value(
                [0.25, -0.5, 1.0], expected_dimensions=3
            ),
        },
    )
    cache = UnderstandingSemanticCache(redis, _ValidationEmbeddings(), settings)

    stats = await cache.validate_pending()

    assert stats == {"examined": 1, "validated": 1, "rejected": 0, "stale": 0}
    assert redis.record["status"] == "validated"
    assert "background_checked" in redis.record["validation_tags"]


# Regression case: background validator repairs cached correlation dependencies.
@pytest.mark.asyncio
async def test_background_validator_repairs_cached_correlation_dependencies() -> None:
    settings = UnderstandingSemanticCacheSettings(
        prompt_version="understand-v2",
        catalog_version="tool-catalog-v1",
    )
    descriptor = _ValidationEmbeddings().descriptor(route_name="knowledge")
    key = (
        f"nerdush:{settings.key_namespace}:{settings.schema_version}:"
        f"{descriptor.index_suffix}:correlation"
    )
    understanding = _understanding("ex4550-01", kind="interface_health")
    understanding.information_needed[0].data_paths = [
        "network.interfaces",
        "junos.diagnostics.operational_rpc",
        "topology.subgraph",
    ]
    redis = _ValidationRedis(
        key,
        {
            "status": "candidate",
            "prompt_version": settings.prompt_version,
            "catalog_version": settings.catalog_version,
            "contextual": "false",
            "context_digest": "",
            "understanding_json": understanding.model_dump_json(),
            "last_validated_at": "0",
            "vector": _vector_to_hash_value(
                [0.25, -0.5, 1.0], expected_dimensions=3
            ),
        },
    )
    cache = UnderstandingSemanticCache(redis, _ValidationEmbeddings(), settings)

    stats = await cache.validate_pending()
    repaired = RequestUnderstanding.model_validate_json(
        redis.record["understanding_json"]
    )

    assert stats["validated"] == 1
    assert "dependencies_enriched" in redis.record["validation_tags"]
    assert "network.snmp_interfaces" in repaired.information_needed[0].data_paths
    assert "network.snmp_neighbors" in repaired.information_needed[0].data_paths


# Regression case: cached intent is rebound to another host.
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


# Regression case: cached junos port plan is enriched after rebinding.
def test_cached_junos_port_plan_is_enriched_after_rebinding() -> None:
    cached = _understanding("ex4550-01", kind="interface_health")
    cached.information_needed[0].data_paths = [
        "network.interfaces",
        "junos.diagnostics.operational_rpc",
        "topology.subgraph",
    ]

    rebound = rebind_understanding(
        cached,
        "Show connected ports of ex4550-01 with VLANs and hosts",
        current_entities=["ex4550-01"],
        similarity=1.0,
    )

    assert rebound is not None
    assert "network.snmp_interfaces" in rebound.information_needed[0].data_paths
    assert "network.snmp_neighbors" in rebound.information_needed[0].data_paths
    assert "network.snmp_interfaces" not in cached.information_needed[0].data_paths


# Regression case: single host template expands to all current hosts.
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


# Regression case: nearby templates for different hosts are not ambiguous.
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


# Regression case: nearby templates with different intents go to llm.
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


# Regression case: cached time window never leaks when current time is unresolved.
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


# Regression case: unknown understanding does not train the cache.
def test_unknown_understanding_does_not_train_the_cache() -> None:
    assert not understanding_is_cacheable(
        RequestUnderstanding(
            request_type="unknown",
            objective="ambiguous",
            confidence=1.0,
        ),
        min_confidence=0.80,
    )
