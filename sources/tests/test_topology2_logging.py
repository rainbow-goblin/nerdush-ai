"""Check diagnostic evidence and payload exclusion on real reader/build paths."""

import asyncio
import json
import logging

import pytest

from nerdush.topology2.build import build
from nerdush.topology2.livestatus import LivestatusError, LivestatusReader, Query
from nerdush.topology2.sources import RawData, parse_inventory, read_all


def _response(value, status=200):
    """Frame UTF-8 test data using the existing fixed16 byte protocol."""

    body = json.dumps(value, ensure_ascii=False).encode()
    return f"{status} {len(body):11d}\n".encode() + body


def _process(monkeypatch, response, stderr=b"", returncode=0):
    """Provide deterministic subprocess results without contacting infrastructure."""

    class Process:
        async def communicate(self, _payload):
            return response, stderr

    process = Process()
    process.returncode = returncode

    async def spawn(*args, **_kwargs):
        assert args == ("socat", "-t", "10", "-T", "60", "-", "UNIX-CONNECT:/unused")
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    return process


def _reader():
    """Exercise a named query and its actual transport/protocol implementation."""

    return LivestatusReader(socket_path="/unused", queries={
        "all_inventory": Query(table="hosts", columns=("name", "mk_inventory")),
    })


@pytest.mark.parametrize("response,stage,measurement", [
    (b"", "header_length", "received_header_bytes=0"),
    (b"short", "header_length", "received_header_bytes=5"),
    (b"x" * 16, "header_format", "stdout_bytes=16"),
    (b"200           3\n[]", "body_length", "declared_body_bytes=3 received_body_bytes=2"),
])
def test_protocol_failures_log_named_query_and_actual_lengths(monkeypatch, caplog, response, stage, measurement):
    _process(monkeypatch, response, b"token=DO_NOT_LOG_STDERR")
    with caplog.at_level(logging.INFO), pytest.raises(LivestatusError):
        asyncio.run(_reader().run("all_inventory"))
    assert "query=all_inventory" in caplog.text
    assert f"stage={stage}" in caplog.text and measurement in caplog.text
    assert "returncode=0" in caplog.text and "socat_close_timeout_s=10" in caplog.text
    assert "DO_NOT_LOG_STDERR" not in caplog.text
    assert "query completed" not in caplog.text


def test_success_logs_row_byte_counts_and_cache_hit_without_inventory_or_filters(monkeypatch, caplog):
    value = [["node", "DO_NOT_LOG_INVENTORY"]]
    response = _response(value)
    _process(monkeypatch, response)
    reader = _reader()
    reader.queries["all_inventory"] = Query(table="hosts", columns=("name", "mk_inventory"),
                                           filters=("name = $target",))
    with caplog.at_level(logging.DEBUG):
        result = asyncio.run(reader.run("all_inventory", target="DO_NOT_LOG_FILTER"))
        assert asyncio.run(reader.run("all_inventory", target="DO_NOT_LOG_FILTER")) == result
    assert result == [{"name": "node", "mk_inventory": "DO_NOT_LOG_INVENTORY"}]
    assert f"stdout_bytes={len(response)}" in caplog.text and "rows=1" in caplog.text
    assert "socat_close_timeout_s=10" in caplog.text
    assert "socat_inactivity_timeout_s=60" in caplog.text
    assert "query cache hit query=all_inventory" in caplog.text
    assert "DO_NOT_LOG" not in caplog.text


def test_concurrent_queries_keep_their_own_correlation_ids(monkeypatch, caplog):
    _process(monkeypatch, _response([["node"]]))
    reader = LivestatusReader(socket_path="/unused", queries={
        name: Query(table="hosts", columns=("name",)) for name in ("first", "second")
    })

    async def run():
        return await asyncio.gather(reader.run("first"), reader.run("second"))

    with caplog.at_level(logging.INFO):
        asyncio.run(run())
    ids = {}
    for record in caplog.records:
        message = record.getMessage()
        if "request_id=" not in message:
            continue
        fields = dict(item.split("=", 1) for item in message.split() if "=" in item)
        ids.setdefault(fields["query"], set()).add(fields["request_id"])
    assert set(ids) == {"first", "second"}
    assert all(len(value) == 1 for value in ids.values())
    assert ids["first"] != ids["second"]


def test_socat_error_reports_safe_category_without_arbitrary_stderr(monkeypatch, caplog):
    _process(monkeypatch, b"", b"connect failed: Connection refused token=DO_NOT_LOG", returncode=1)
    with caplog.at_level(logging.INFO), pytest.raises(LivestatusError) as error:
        asyncio.run(_reader().run("all_inventory"))
    assert "returncode=1" in caplog.text and "stderr_reason=connection_refused" in caplog.text
    assert "DO_NOT_LOG" not in caplog.text and "DO_NOT_LOG" not in str(error.value)


def test_non_success_status_never_echoes_response_payload(monkeypatch, caplog):
    _process(monkeypatch, _response({"secret": "DO_NOT_LOG_BODY"}, status=500))
    with caplog.at_level(logging.INFO), pytest.raises(LivestatusError, match="status 500") as error:
        asyncio.run(_reader().run("all_inventory"))
    assert "stage=status status=500" in caplog.text
    assert "DO_NOT_LOG" not in caplog.text and "DO_NOT_LOG" not in str(error.value)


@pytest.mark.parametrize("value,stage", [({"secret": "DO_NOT_LOG_BODY"}, "row_shape"),
                                         ([["DO_NOT_LOG_BODY"]], "column_count")])
def test_invalid_row_shapes_log_validation_stage_without_content(monkeypatch, caplog, value, stage):
    _process(monkeypatch, _response(value))
    with caplog.at_level(logging.INFO), pytest.raises(LivestatusError):
        asyncio.run(_reader().run("all_inventory"))
    assert f"stage={stage}" in caplog.text and "DO_NOT_LOG" not in caplog.text


def test_spawn_failure_logs_errno(monkeypatch, caplog):
    async def spawn(*_args, **_kwargs):
        raise FileNotFoundError(2, "DO_NOT_LOG_PATH")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with caplog.at_level(logging.INFO), pytest.raises(FileNotFoundError):
        asyncio.run(_reader().run("all_inventory"))
    assert "transport spawn failed" in caplog.text and "errno=2" in caplog.text
    assert "DO_NOT_LOG" not in caplog.text


def test_timeout_has_transport_measurements_and_preserves_error(monkeypatch, caplog):
    class Process:
        returncode = None
        killed = False

        async def communicate(self, _payload):
            raise asyncio.TimeoutError

        def kill(self):
            self.killed = True

        async def wait(self):
            self.returncode = -9

    process = Process()

    async def spawn(*_args, **_kwargs):
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with caplog.at_level(logging.INFO), pytest.raises(LivestatusError, match="did not answer in time"):
        asyncio.run(_reader().run("all_inventory"))
    assert process.killed
    assert "transport timeout" in caplog.text and "returncode=-9" in caplog.text


def test_source_inventory_failure_is_not_reported_as_missing_hardware_identity(caplog):
    class Reader:
        def forget(self):
            pass

        async def run(self, name):
            if name == "all_inventory":
                raise LivestatusError("Livestatus returned an incomplete response header")
            if name == "all_hosts":
                return [{"name": "node"}]
            return [{"host_name": "node", "description": "CPU load"}]

    with caplog.at_level(logging.DEBUG):
        raw = asyncio.run(read_all(Reader()))
        snapshot = build(raw)
    assert len(snapshot.monitoring_targets) == 1 and not snapshot.hosts
    assert "source read failed" in snapshot.skipped_hosts["node"]
    assert "not evaluated" in snapshot.skipped_hosts["node"]
    assert "TOPOLOGY2 collected outcome=failed" in caplog.text
    assert "TOPOLOGY2 build completed outcome=failed" in caplog.text
    assert "skipped_by_reason={'inventory_source_failed': 1}" in caplog.text
    assert "no hardware identity" not in caplog.text


@pytest.mark.parametrize("failure,inventory,reason", [
    ({"inventory:node": "inventory is not JSON"}, {}, "inventory parse failed"),
    ({}, {}, "inventory is absent"),
    ({}, {"node": {}}, "no hardware identity"),
])
def test_skip_reasons_distinguish_invalid_absent_and_unidentified_inventory(caplog, failure, inventory, reason):
    with caplog.at_level(logging.DEBUG):
        snapshot = build(RawData(hosts={"node": {}}, inventory=inventory, failures=failure))
    assert reason in snapshot.skipped_hosts["node"] and reason in caplog.text
    assert "build completed outcome=degraded" in caplog.text


def test_inventory_summary_counts_empty_invalid_and_accepted_rows(caplog):
    failures = {}
    with caplog.at_level(logging.INFO):
        trees = parse_inventory([
            {"name": "empty", "mk_inventory": ""},
            {"name": "bad_json", "mk_inventory": "DO_NOT_LOG_INVALID"},
            {"name": "bad_shape", "mk_inventory": "[]"},
            {"name": "valid", "mk_inventory": '{"Nodes": {}}'},
        ], failures)
    assert set(trees) == {"valid"} and len(failures) == 2
    assert "rows=4 accepted=1 empty=1 invalid=2" in caplog.text
    assert "DO_NOT_LOG" not in caplog.text


def test_clean_empty_build_reports_ok(caplog):
    with caplog.at_level(logging.INFO):
        build(RawData())
    assert "build completed outcome=ok" in caplog.text
