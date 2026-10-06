from __future__ import annotations

from nerdush.memory.sessions import SessionRepository


class _PipelineRecorder:
    # Initialize _PipelineRecorder from the supplied settings and collaborators.
    def __init__(self) -> None:
        self.increments: list[tuple[str, str, int]] = []
        self.mappings: list[tuple[str, dict[str, str]]] = []

    # Set up the test scenario for hincrby.
    def hincrby(self, key: str, field: str, value: int) -> "_PipelineRecorder":
        self.increments.append((key, field, value))
        return self

    # Set up the test scenario for hset.
    def hset(
        self,
        key: str,
        *,
        mapping: dict[str, str],
    ) -> "_PipelineRecorder":
        self.mappings.append((key, mapping))
        return self


def test_session_usage_ignores_legacy_classifier_counters() -> None:
    pipeline = _PipelineRecorder()
    SessionRepository._pipeline_record_llm_usage(
        pipeline, "session-meta",
        {"calls": 1, "prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13,
         "understanding_requests": 1, "understanding_cache_hits": 1,
         "last_understanding_source": "semantic_cache"},
        updated_at=123.0,
    )
    assert ("session-meta", "llm_calls", 1) in pipeline.increments
    assert ("session-meta", "llm_total_tokens", 13) in pipeline.increments
    assert not any("understanding" in field for _, field, _ in pipeline.increments)
    assert not any("understanding" in field for _, mapping in pipeline.mappings for field in mapping)


def test_chat_status_preserves_provider_cache_and_drops_classifier_cache():
    from nerdush.message_formats import default_message_formats
    formats = default_message_formats()
    template = formats.templates["commands.status"]
    assert "{cache_ratio" in template
    assert "{prompt_volume}" in template
    assert "understanding_cache" not in template
    assert "commands.cache" not in formats.templates
    assert "commands.cache_unmeasured" not in formats.templates
