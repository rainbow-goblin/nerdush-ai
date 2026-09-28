from nerdush.observability import RequestTimingRegistry


# Regression case: request timing registry records phases and recent order.
def test_request_timing_registry_records_phases_and_recent_order() -> None:
    registry = RequestTimingRegistry(max_completed=3)
    registry.start("r1", "thread-a")
    registry.add("r1", "routing", 0.2)
    registry.add("r1", "model_invoke", 1.5)
    registry.add("r1", "model_invoke", 0.5)
    registry.finish("r1", success=True)

    item = registry.recent(1)[0]
    assert item.request_id == "r1"
    assert item.thread_id == "thread-a"
    assert item.success is True
    assert item.total_seconds is not None
    assert item.phases["routing"] == 0.2
    assert item.phases["model_invoke"] == 2.0
