import json

import pytest

from nerdush.data_integrity import (
    DataIntegrityError,
    assert_lossless_json_transform,
    assert_lossless_parts,
    assert_payload_hash,
)

from nerdush.tool_serialization import (
    TABLE_FORMAT,
    serialize_tool_result,
)


# Regression case: integrity rejects changed number removed row and scalar type.
def test_integrity_rejects_changed_number_removed_row_and_scalar_type() -> None:
    source = json.dumps({"rows": [{"host": "sw1", "count": 43}, {"host": "sw2", "count": 0}]})
    for corrupted in (
        '{"rows":[{"host":"sw1","count":42},{"host":"sw2","count":0}]}',
        '{"rows":[{"host":"sw1","count":43}]}',
        '{"rows":[{"host":"sw1","count":43},{"host":"sw2","count":false}]}',
    ):
        with pytest.raises(DataIntegrityError):
            assert_lossless_json_transform(source, corrupted)


# Regression case: integrity rejects changed cached bytes and missing page.
def test_integrity_rejects_changed_cached_bytes_and_missing_page() -> None:
    import hashlib

    source = '{"count":43,"rows":["a","b"]}'
    digest = hashlib.sha256(source.encode()).hexdigest()
    assert_payload_hash(source, digest)
    with pytest.raises(DataIntegrityError):
        assert_payload_hash(source.replace("43", "42"), digest)
    assert_lossless_parts(source, [source[:8], source[8:]])
    with pytest.raises(DataIntegrityError):
        assert_lossless_parts(source, [source[:8]])


# Regression case: serialization handles nested tables and every leaf.
def test_serialization_handles_nested_tables_and_every_leaf() -> None:
    source = {
        "racks": [{"id": "a", "ports": [{"slot": 1, "up": True}, {"slot": 2, "up": False}]},
                  {"id": "b", "ports": [{"slot": 3, "up": None}, {"slot": 4, "up": 0}]}],
        "count": 4,
    }
    result = serialize_tool_result(source)
    assert_lossless_json_transform(json.dumps(source), result.payload)


# Regression case: non json values are normalized before reversible compaction.
def test_non_json_values_are_normalized_before_reversible_compaction() -> None:
    from datetime import UTC, datetime

    source = [{1: datetime(2026, 9, 24, tzinfo=UTC), "count": 43},
              {1: datetime(2026, 9, 25, tzinfo=UTC), "count": 0}]
    result = serialize_tool_result(source)
    assert_lossless_json_transform(json.dumps(source, default=str), result.payload)


# Regression case: serialization rejects colliding json object keys.
def test_serialization_rejects_colliding_json_object_keys() -> None:
    with pytest.raises(DataIntegrityError, match="duplicate JSON field"):
        serialize_tool_result({1: "first", "1": "second"})


# Expand the requested value.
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


# Regression case: homogeneous rows use lossless table encoding.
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


# Regression case: nested monitoring payload compacts each homogeneous collection.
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


# Regression case: different row schemas are not forced into a table.
def test_different_row_schemas_are_not_forced_into_a_table() -> None:
    source = [
        {"host": "node1", "state": 2},
        {"host": "node2", "state": 1, "extra": None},
    ]

    serialized = serialize_tool_result(source)
    decoded = json.loads(serialized.payload)

    assert serialized.encoding == "json"
    assert decoded == source


# Regression case: single detailed object is preserved without field filtering.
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


# Regression case: json mode is exact v070 representation.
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


# Regression case: large result keeps every record and scalar value.
def test_large_result_keeps_every_record_and_scalar_value() -> None:
    source = {
        "hosts": [
            {"host": f"node-{index}", "raw": "x" * 1_000}
            for index in range(40)
        ],
        "deep": {"field-" + str(index): index for index in range(50)},
    }

    serialized = serialize_tool_result(source)

    assert serialized.payload_chars > 16_000
    assert serialized.encoding in {"json", TABLE_FORMAT}
    assert _expand(json.loads(serialized.payload)) == source
    assert "node-39" in serialized.payload
    assert "field-49" in serialized.payload
