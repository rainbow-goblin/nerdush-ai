from nerdush.observability.request_timing import RequestTimingRegistry


# Regression case: failed request is visible without persisted turn.
def test_failed_request_is_visible_without_persisted_turn() -> None:
    registry = RequestTimingRegistry()
    registry.start("failed-request", "thread:1")
    registry.finish("failed-request", success=False)
    registry.start("successful-request", "thread:1")
    registry.finish("successful-request", success=True)
    assert registry.thread_summary("thread:1") == {
        "observed": 2, "failed": 1,
        "contract_failed": 0, "last_answer_contract": {},
        "last_failed_request_id": "failed-request",
    }
