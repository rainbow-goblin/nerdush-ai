import json

from nerdush.tool_serialization import (
    SEMANTIC_SUMMARY_FORMAT,
    TABLE_FORMAT,
    serialize_tool_result,
)


def _expand(value):
    if isinstance(value, dict):
        if value.get("format") == TABLE_FORMAT and set(value) == {
            "format",
            "columns",
            "rows",
        }:
            columns = value["columns"]
            return [
                {column: _expand(cell) for column, cell in zip(columns, row)}
                for row in value["rows"]
            ]
        return {key: _expand(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand(item) for item in value]
    return value


def test_homogeneous_rows_use_lossless_table_encoding() -> None:
    source = [
        {
            "host_name": "node1",
            "description": "Filesystem /var",
            "state": 2,
            "plugin_output": "CRIT - usage 97% | used=97%;90;95",
            "groups": ["linux", "prod"],
            "acknowledged": 0,
        },
        {
            "host_name": "node2",
            "description": "CPU utilization",
            "state": 1,
            "plugin_output": "WARN - user=84.2%\nsecond line remains intact",
            "groups": ["linux", "workers"],
            "acknowledged": 1,
        },
    ]

    serialized = serialize_tool_result(source)
    decoded = json.loads(serialized.payload)

    assert serialized.encoding == TABLE_FORMAT
    assert _expand(decoded) == source
    assert "second line remains intact" in serialized.payload
    assert serialized.payload_chars < serialized.baseline_chars


def test_nested_monitoring_payload_compacts_each_homogeneous_collection() -> None:
    services = [
        {"host": f"node{i}", "service": "CPU", "state": 2, "output": "x" * 30}
        for i in range(20)
    ]
    source = {
        "window_minutes": 60,
        "problems_only": True,
        "hosts": [],
        "services": services,
    }

    serialized = serialize_tool_result(source)
    decoded = json.loads(serialized.payload)

    assert decoded["services"]["format"] == TABLE_FORMAT
    assert _expand(decoded) == source
    assert serialized.payload_chars < serialized.baseline_chars * 0.7


def test_different_row_schemas_are_not_forced_into_a_table() -> None:
    source = [
        {"host": "node1", "state": 2},
        {"host": "node2", "state": 1, "extra": None},
    ]

    serialized = serialize_tool_result(source)
    decoded = json.loads(serialized.payload)

    assert serialized.encoding == "json"
    assert decoded == source


def test_single_detailed_object_is_preserved_without_field_filtering() -> None:
    source = {
        "found": True,
        "service": {
            "host_name": "node1",
            "description": "Filesystem /var",
            "plugin_output": "CRIT " + "detail " * 100,
            "long_plugin_output": "line1\nline2\nline3",
            "perf_data": "used=97%;90;95",
            "groups": ["prod", "linux"],
        },
    }

    serialized = serialize_tool_result(source)
    decoded = json.loads(serialized.payload)

    assert decoded == source
    assert "long_plugin_output" in serialized.payload
    assert "line3" in serialized.payload


def test_json_mode_is_exact_v070_representation() -> None:
    source = [
        {"host": "node1", "state": 2, "output": "CRIT"},
        {"host": "node2", "state": 1, "output": "WARN"},
    ]

    serialized = serialize_tool_result(source, mode="json")

    assert serialized.encoding == "json"
    assert serialized.payload == json.dumps(source, ensure_ascii=False, default=str)
    assert serialized.payload_chars == serialized.baseline_chars
    assert serialized.chars_saved == 0


def test_oversized_result_uses_explicit_semantic_safety_summary() -> None:
    source = {
        "hosts": [
            {"host": f"node-{index}", "raw": "x" * 1_000}
            for index in range(40)
        ]
    }

    serialized = serialize_tool_result(source, max_model_chars=1_000)
    decoded = json.loads(serialized.payload)

    assert serialized.encoding == SEMANTIC_SUMMARY_FORMAT
    assert serialized.payload_chars <= 1_000
    assert decoded["coverage"]["complete"] is False
    assert decoded["coverage"]["reason"] == "model_result_budget"
    assert decoded["summary"]["hosts"]["count"] == 40


def test_marginally_oversized_result_keeps_scalar_leaf_values() -> None:
    """A result that only slightly exceeds the budget must not lose every value.

    Regression for the 0.9.10 conversation-path defect where a 20k-character
    inspect_infrastructure result collapsed into a ~700-character field-name
    skeleton, and the model correctly reported that no monitoring details were
    returned.
    """

    source = {
        "targets": {
            "intkvm1": {
                "monitoring": {
                    "host": "intkvm1",
                    "state": "UP",
                    "services": {"ok": 48, "warn": 0, "crit": 0},
                },
                "inventory": {
                    "interfaces": [
                        {"name": f"eth{index}", "notes": "y" * 160}
                        for index in range(120)
                    ]
                },
            }
        }
    }

    serialized = serialize_tool_result(source, max_model_chars=16_000)
    decoded = json.loads(serialized.payload)

    assert serialized.encoding == SEMANTIC_SUMMARY_FORMAT
    assert serialized.payload_chars <= 16_000
    monitoring = decoded["summary"]["targets"]["intkvm1"]["monitoring"]
    assert monitoring["state"] == "UP"
    assert monitoring["services"]["ok"] == 48
    assert decoded["coverage"]["detail_level"]["max_depth"] >= 4
