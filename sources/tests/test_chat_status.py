from __future__ import annotations

from nerdush.memory.sessions import SessionRepository
from nerdush.telegram.handlers import _understanding_cache_status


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


# Regression case: understanding cache status reports session hit rate.
def test_understanding_cache_status_reports_session_hit_rate() -> None:
    line = _understanding_cache_status(
        {
            "understanding_requests": "8",
            "understanding_cache_hits": "3",
        }
    )

    assert line == (
        "Understand semantic cache: 37.5% "
        "(3/8; 3 LLM calls avoided)"
    )


# Regression case: understanding cache status is explicit before first measurement.
def test_understanding_cache_status_is_explicit_before_first_measurement() -> None:
    assert _understanding_cache_status({}) == (
        "Understand semantic cache: n/a (0/0 measured requests)"
    )


# Regression case: session metadata persists understanding cache counters.
def test_session_metadata_persists_understanding_cache_counters() -> None:
    pipeline = _PipelineRecorder()

    SessionRepository._pipeline_record_llm_usage(
        pipeline,
        "session-meta",
        {
            "understanding_requests": 1,
            "understanding_cache_hits": 1,
            "last_understanding_source": "semantic_cache",
        },
        updated_at=123.0,
    )

    assert ("session-meta", "understanding_requests", 1) in pipeline.increments
    assert (
        "session-meta",
        "understanding_cache_hits",
        1,
    ) in pipeline.increments
    assert pipeline.mappings[-1][1]["understanding_last_source"] == (
        "semantic_cache"
    )
