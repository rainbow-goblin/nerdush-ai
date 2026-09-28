from nerdush.tool_runtime import (
    canonical_arguments,
    current_tool_state,
    disable_model_collection,
    loggable_arguments,
    lookup_compatible_entry,
    lookup_entry,
    mark_visible,
    record_call,
    remember_entry,
    remember_model_view,
    request_snapshot,
    reserve_model_tool_call,
    set_tool_request_evidence_requirements,
    tool_call_origin,
    tool_request_scope,
)


# Regression case: request scope preserves original user text.
def test_request_scope_preserves_original_user_text() -> None:
    with tool_request_scope("r-language", user_text="Проведи анализ node3"):
        state = current_tool_state()
        assert state is not None
        assert state.user_text == "Проведи анализ node3"


# Regression case: canonical arguments are order independent.
def test_canonical_arguments_are_order_independent() -> None:
    left = canonical_arguments({"b": 2, "a": {"y": 2, "x": 1}})
    right = canonical_arguments({"a": {"x": 1, "y": 2}, "b": 2})
    assert left == right


# Regression case: request cache visibility and snapshot.
def test_request_cache_visibility_and_snapshot() -> None:
    args = {"host": "", "limit": 100}
    with tool_request_scope("r1"):
        with tool_call_origin("runtime-evidence"):
            entry = remember_entry(
                name="get_problem_services",
                arguments=args,
                payload="FULL",
                payload_chars=4,
                baseline_chars=10,
                encoding="table-v1",
                visible_to_model=False,
            )
            assert entry is not None
            record_call(
                name="get_problem_services",
                arguments=args,
                evidence_id=entry.evidence_id,
                cache_hit=False,
                returned_reference=False,
                result_chars=4,
                baseline_result_chars=10,
                duration_ms=2,
            )

        cached = lookup_entry("get_problem_services", args)
        assert cached is not None
        assert cached.visible_to_model is False
        mark_visible("get_problem_services", args)
        assert cached.visible_to_model is False
        view = remember_model_view(cached, payload='{"state":"UP"}')
        assert view is not None and view.visible_to_model is True
        assert view.source_refs == (cached.evidence_ref,)

        snapshot = request_snapshot()
        assert snapshot["request_id"] == "r1"
        assert snapshot["calls"][0]["origin"] == "runtime-evidence"
        assert snapshot["entries"][0]["evidence_id"] == "E1"
        assert snapshot["entries"][0]["evidence_kind"] == "raw"
        assert snapshot["entries"][1]["evidence_kind"] == "model_view"


# Regression case: bulk inventory preserves hosts as evidence target.
def test_bulk_inventory_preserves_hosts_as_evidence_target() -> None:
    with tool_request_scope("bulk-inventory"):
        entry = remember_entry(
            name="get_network_inventory",
            arguments={"hosts": "a-vm,b-vm", "fields": "memory_mb"},
            payload='{"results":[]}',
            payload_chars=14,
            baseline_chars=14,
            encoding="json",
            visible_to_model=False,
        )
        assert entry is not None
        assert entry.target == "a-vm,b-vm"


# Regression case: loggable arguments keep operational values but redact freeform
# content.
def test_loggable_arguments_keep_operational_values_but_redact_freeform_content() -> None:
    args = {
        "host": "gpu-dm3",
        "limit": 50,
        "operation": "route",
        "selector": "192.0.2.1/32",
        "table": "inet.0",
        "query": "sensitive free-form text",
        "evidence": "large evidence payload",
    }
    logged = loggable_arguments(args, content_enabled=False)
    assert logged["host"] == "gpu-dm3"
    assert logged["limit"] == 50
    assert logged["operation"] == "route"
    assert logged["selector"] == "192.0.2.1/32"
    assert logged["table"] == "inet.0"
    assert logged["query"] == "<redacted>"
    assert logged["evidence"] == "<redacted>"


# Regression case: request cache freshness and refresh replacement.
def test_request_cache_freshness_and_refresh_replacement() -> None:
    from nerdush.tool_runtime import entry_is_fresh

    args = {"host": "", "limit": 100}
    with tool_request_scope("freshness"):
        first = remember_entry(
            name="get_problem_services",
            arguments=args,
            payload="OLD",
            payload_chars=3,
            baseline_chars=3,
            encoding="json",
            visible_to_model=True,
        )
        assert first is not None
        assert entry_is_fresh(
            first,
            10.0,
            now_monotonic=first.fetched_monotonic + 9.999,
        )
        assert not entry_is_fresh(
            first,
            10.0,
            now_monotonic=first.fetched_monotonic + 10.001,
        )

        refreshed = remember_entry(
            name="get_problem_services",
            arguments=args,
            payload="NEW",
            payload_chars=3,
            baseline_chars=3,
            encoding="json",
            visible_to_model=True,
            replace_existing=True,
        )
        assert refreshed is not None
        assert refreshed.evidence_id == "E2"
        assert refreshed.payload == "NEW"
        assert lookup_entry("get_problem_services", args) is refreshed


# Regression case: evidence part reservation preserves slots for reader.
def test_evidence_part_reservation_preserves_slots_for_reader() -> None:
    with tool_request_scope(
        "reserved-reader",
        max_model_tool_calls=6,
        reserved_evidence_part_tool_calls=2,
    ):
        for index in range(4):
            allowed, reason = reserve_model_tool_call(
                "get_host_context", {"host": f"node{index}"}
            )
            assert allowed is True
            assert reason == ""

        allowed, reason = reserve_model_tool_call(
            "get_recent_state_changes", {"host": "node4"}
        )
        assert allowed is False
        assert reason == "model_tool_call_reserved_for_evidence_parts"

        for index in range(2):
            allowed, reason = reserve_model_tool_call(
                "read_evidence_parts",
                {"evidence_refs": f"r:E{index}:part:1", "max_parts": 16},
            )
            assert allowed is True
            assert reason == ""


# Regression case: completed broker plan blocks collection but keeps evidence reader.
def test_completed_broker_plan_blocks_collection_but_keeps_evidence_reader() -> None:
    with tool_request_scope("planned", max_model_tool_calls=6):
        disable_model_collection()

        allowed, reason = reserve_model_tool_call(
            "inspect_infrastructure", {"targets": "a-vm,b-vm"}
        )
        assert allowed is False
        assert reason == "planned_evidence_complete"

        allowed, reason = reserve_model_tool_call(
            "read_evidence_parts",
            {"evidence_refs": "planned:E1:part:2", "max_parts": 16},
        )
        assert allowed is True
        assert reason == ""


# Regression case: route evidence requirements are available to tools.
def test_route_evidence_requirements_are_available_to_tools() -> None:
    with tool_request_scope("r-evidence"):
        set_tool_request_evidence_requirements(
            {
                "data_paths": ["logs.system.lines"],
                "sections": ["logs"],
            }
        )
        state = current_tool_state()
        assert state is not None
        assert state.evidence_data_paths == ("logs.system.lines",)
        assert state.evidence_sections == ("logs",)

# Regression case: compatible lookup reconciles tool schema defaults.
def test_compatible_lookup_reconciles_tool_schema_defaults() -> None:
    planned = {"host": "ex4550-01", "operation": "interfaces"}
    executed = {**planned, "selector": "", "detail": "terse"}

    with tool_request_scope("reconcile-defaults"):
        entry = remember_entry(
            name="get_junos_interfaces",
            arguments=executed,
            payload='{"data": {}}',
            payload_chars=12,
            baseline_chars=12,
            encoding="json",
            visible_to_model=False,
        )

        assert lookup_compatible_entry("get_junos_interfaces", planned) is entry
