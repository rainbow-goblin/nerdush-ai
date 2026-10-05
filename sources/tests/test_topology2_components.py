"""Same-access collection on nested components, exact metrics and source identity."""

import asyncio
import inspect
from copy import deepcopy
from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from nerdush.topology2.build import build
from nerdush.topology2.catalogue import compile_catalogue, default_catalogue
from nerdush.topology2.dump import as_tree
from nerdush.topology2.live import LiveContextRequired, LiveUnavailable
from nerdush.topology2.livestatus import LivestatusError, build_reader
from nerdush.topology2.metrics import parse_metrics
from nerdush.topology2.records import Port, to_mapping
from nerdush.topology2.schema import Declaration
from nerdush.topology2.sources import RawData


def graph(descriptors, *, catalogue=None, identified=True):
    """Build from metadata only: no readings are available during projection."""
    inventory = {"node": {"Nodes": {"hardware": {"Nodes": {"system": {"Attributes": {"Pairs": {
        "uuid": "00000000-0000-0000-0000-000000000001",
    }}}}}}}} if identified else {}
    result = build(RawData(hosts={"node": {"name": "node", "labels": {"cmk/os_family": "linux"}}},
                           inventory=inventory, services={"node": [
                               {"description": description, "check_command": command}
                               for description, command in descriptors
                           ]}), catalogue=catalogue)
    owner = next(iter(result.hosts.values())) if identified else result.monitoring_targets["node"]
    return result, owner


def response(monkeypatch, readings, *, catalogue=None, fault=None):
    reader = build_reader("/unused", catalogue or default_catalogue(), timeout_seconds=2)
    calls = []

    async def query(self, lines):
        calls.append(tuple(lines))
        await asyncio.sleep(0)
        if fault:
            raise fault
        name = next(v.removeprefix("Filter: description = ") for v in lines
                    if v.startswith("Filter: description = "))
        columns = next(v[9:].split() for v in lines if v.startswith("Columns: "))
        value = {"host_name": "node", "description": name, "state": 0, "hard_state": 0,
                 "plugin_output": "current", "long_plugin_output": "", "perf_data": "",
                 "last_check": 100, "next_check": 200, "last_state_change": 50,
                 "acknowledged": 0, "scheduled_downtime_depth": 0, **readings[name]}
        return [[value[column] for column in columns]]

    monkeypatch.setattr(type(reader), "_request", query)
    return reader, calls


def test_cpu_properties_and_service_metrics_collect_on_every_access(monkeypatch):
    snapshot, h = graph([("CPU utilization", "check_mk-kernel_util"), ("CPU load", "check_mk-cpu_loads")])
    readings = {"CPU utilization": {"perf_data": "wait=3.25;;;; util=12.5;;;; user=7;;;;"},
                "CPU load": {"perf_data": "load1=2.75;;;; load5=1.5;;;; load15=1;;;;"}}
    reader, calls = response(monkeypatch, readings)
    before = as_tree(snapshot)
    assert not calls

    def consume(_):
        value = h.hardware.cpu.iowait_percent
        assert not inspect.isawaitable(value)
        assert h.services["CPU utilization"].metrics["wait"].value == Decimal("3.25")
        return value, h.hardware.cpu.load1, h.hardware.cpu.guest

    assert asyncio.run(snapshot.request(reader, consume)) == (3.25, 2.75, None)
    assert len(calls) == 7
    readings["CPU utilization"]["perf_data"] = "wait=6;;;;"
    assert asyncio.run(snapshot.request(reader, lambda _: h.hardware.cpu.iowait_percent)) == 6.0
    assert len(calls) == 9
    assert as_tree(snapshot) == before
    with pytest.raises(LiveContextRequired):
        _ = h.hardware.cpu.iowait_percent


def test_static_component_access_does_not_collect(monkeypatch):
    snapshot, h = graph([("CPU load", "check_mk-cpu_loads")])
    reader, calls = response(monkeypatch, {"CPU load": {}})
    assert asyncio.run(snapshot.request(reader, lambda _: h.hardware.cpu.model)) is None
    assert calls == []


def test_repeated_component_accesses_and_service_alias_return_new_readings(monkeypatch):
    snapshot, h = graph([("Memory", "check_mk-mem_linux")])
    readings = {"Memory": {"perf_data": "mem_total=1000;;;;"}}
    reader, calls = response(monkeypatch, readings)
    before = as_tree(snapshot)

    def consume(_):
        first = h.hardware.memory.live
        readings["Memory"]["perf_data"] = "mem_total=2000;;;;"
        second = h.hardware.memory.live
        assert first is not second
        assert (first.mem_total, second.mem_total) == (1000, 2000)
        readings["Memory"]["perf_data"] = "mem_total=3000;;;;"
        assert h.hardware.memory.mem_total == 3000
        readings["Memory"]["perf_data"] = "mem_total=4000;;;;"
        assert h.services["Memory"].metrics["mem_total"].value == Decimal(4000)

    asyncio.run(snapshot.request(reader, consume))
    assert len(calls) == 4
    assert as_tree(snapshot) == before


def test_component_failure_can_retry_in_the_same_consumer(monkeypatch):
    snapshot, h = graph([("Memory", "check_mk-mem_linux")])
    reader, calls = response(monkeypatch, {"Memory": {"perf_data": "mem_total=1000;;;;"}})
    successful_query = type(reader)._request
    attempts = []

    async def query(self, lines):
        attempts.append(tuple(lines))
        if len(attempts) == 1:
            raise LivestatusError("temporary failure")
        return await successful_query(self, lines)

    monkeypatch.setattr(type(reader), "_request", query)

    def consume(_):
        with pytest.raises(LivestatusError, match="temporary failure"):
            _ = h.hardware.memory.mem_total
        return h.hardware.memory.mem_total

    assert asyncio.run(snapshot.request(reader, consume)) == 1000
    assert len(attempts) == 2
    assert len(calls) == 1


def test_memory_anomaly_and_exact_integer_survive(monkeypatch):
    snapshot, h = graph([("Memory", "check_mk-mem_linux")])
    reader, _ = response(monkeypatch, {"Memory": {"perf_data":
        "hugetlb=144115188075855872;;;; mem_total=152054800384;;;; cached=67890;;;;"}})

    def consume(_):
        memory = h.hardware.memory.live
        assert memory.hugetlb == 144115188075855872
        assert memory.mem_total == 152054800384
        assert memory.cached == 67890
        assert memory.sources[0].observation.metrics["hugetlb"].value == Decimal(144115188075855872)
        assert any("hugetlb exceeds mem_total" in issue for issue in memory.issues)

    asyncio.run(snapshot.request(reader, consume))


def test_gpu_checks_join_only_on_reported_pci_and_work_without_host_identity(monkeypatch):
    pci = "00000000:01:00.0"
    temperature = f"Nvidia GPU Temperature {pci}"
    utilization = f"Nvidia GPU Utilization {pci}"
    snapshot, target = graph([(temperature, "check_mk-nvidia_smi_temperature"),
                              (utilization, "check_mk-nvidia_smi_gpu_util"),
                              ("Interface gpu-dm NET52", "check_mk-lnx_if")], identified=False)
    reader, calls = response(monkeypatch, {temperature: {"perf_data": "temp=42;75;85;;"},
                                          utilization: {"perf_data": "gpu_utilization=90;;;;"}})
    assert list(target.hardware.gpus) == [pci]
    gpu = target.hardware.gpus[pci]
    assert gpu.model is None
    assert asyncio.run(snapshot.request(reader, lambda _: (gpu.temp, gpu.gpu_utilization))) == (42.0, 90.0)
    assert len(calls) == 4
    assert snapshot.hosts == {}


def test_ipmi_statuses_are_objects_without_invented_temperatures(monkeypatch):
    snapshot, h = graph([("IPMI Sensor Summary", "check_mk-ipmi")])
    reader, _ = response(monkeypatch, {"IPMI Sensor Summary": {"long_plugin_output":
        "2 sensors in total\\n1 sensors skipped\\nCPU_TEMP: ok (events)\\nSYS_FAN1: ns (no reading)\n"}})

    def consume(_):
        live = h.hardware.sensor_groups["IPMI Sensor Summary"].live
        assert [(s.name, s.status) for s in live.sensors] == [("CPU_TEMP", "ok"), ("SYS_FAN1", "ns")]
        assert not hasattr(live.sensors[0], "temperature")
        assert not live.issues

    asyncio.run(snapshot.request(reader, consume))


def test_filesystem_keeps_source_native_quantities_and_thresholds(monkeypatch):
    snapshot, h = graph([("Filesystem /", "check_mk-df")])
    reader, _ = response(monkeypatch, {"Filesystem /": {"perf_data": "fs_used=123.75;80;90;0;200"}})

    def consume(_):
        filesystem = h.storage.filesystems["/"].live
        assert filesystem.fs_used == 123.75
        metric = filesystem.metrics["Filesystem /"]["fs_used"]
        assert metric.warning.upper == Decimal(80)
        assert metric.maximum == Decimal(200)
        assert metric.unit == ""

    asyncio.run(snapshot.request(reader, consume))


def test_port_binding_uses_index_and_refuses_ambiguous_descriptions(monkeypatch):
    snapshot, h = graph([("Interface 00001", "check_mk-if64"), ("Interface Ethernet", "check_mk-if64")])
    h.hardware.ports = {"eno1": Port(name="eno1", snmp_index=1, snmp_description="Ethernet"),
                        "eno2": Port(name="eno2", snmp_index=2, snmp_description="Ethernet")}
    reader, calls = response(monkeypatch, {"Interface 00001": {"perf_data": "in=123;;;; out=456;;;;"},
                                          "Interface Ethernet": {"perf_data": "in=999;;;;"}})

    def consume(_):
        assert h.hardware.ports["eno1"].inbound == 123.0
        assert h.hardware.ports["eno2"].inbound is None
        assert any("ambiguous component identity" in v for v in h.hardware.ports["eno2"].live.issues)
        assert h.network.monitored_interfaces["Ethernet"].inbound == 999.0

    asyncio.run(snapshot.request(reader, consume))
    assert len(calls) == 2


def test_multiple_memory_sources_stay_distinct(monkeypatch):
    snapshot, h = graph([("Memory A", "check_mk-mem_linux"), ("Memory B", "check_mk-mem_linux")])
    reader, _ = response(monkeypatch, {"Memory A": {"perf_data": "mem_total=100;;;;"},
                                      "Memory B": {"perf_data": "mem_total=200;;;;"}})

    def consume(_):
        observation = h.hardware.memory.live
        assert observation.mem_total is None
        assert [s.description for s in observation.sources] == ["Memory A", "Memory B"]
        assert any("ambiguous source" in v for v in observation.issues)
        assert observation.metrics["Memory A"]["mem_total"].value == 100

    asyncio.run(snapshot.request(reader, consume))


@pytest.mark.parametrize("fault", [LivestatusError("timeout"), LivestatusError("connection refused")])
def test_transport_errors_do_not_become_missing_metrics(monkeypatch, fault):
    snapshot, h = graph([("Memory", "check_mk-mem_linux")])
    reader, _ = response(monkeypatch, {}, fault=fault)
    with pytest.raises(LivestatusError, match=str(fault)):
        asyncio.run(snapshot.request(reader, lambda _: h.hardware.memory.mem_total))


def test_returned_service_identity_is_checked_for_components(monkeypatch):
    snapshot, h = graph([("Memory", "check_mk-mem_linux")])
    reader, _ = response(monkeypatch, {"Memory": {"host_name": "other"}})
    with pytest.raises(LiveUnavailable, match="different bound object"):
        asyncio.run(snapshot.request(reader, lambda _: h.hardware.memory.mem_total))


def test_new_component_property_is_declared_without_python_edits(monkeypatch):
    original = default_catalogue()
    document_schema = yaml.safe_load((Path(__file__).parents[1] / "topology_spec/schema.yml").read_text())
    document_schema["kinds"]["CpuLive"]["fields"]["interrupt_rate"] = {"type": "float", "unit": "per_second"}
    schema = Declaration(document_schema)
    document = deepcopy(original.document)
    document["components"]["cpu"]["fields"]["interrupt_rate"] = {"metric": "interrupts", "units": [""]}
    catalogue = compile_catalogue(document, schema)
    snapshot, h = graph([("CPU utilization", "check_mk-kernel_util")], catalogue=catalogue)
    reader, _ = response(monkeypatch, {"CPU utilization": {"perf_data": "interrupts=42.5;;;;"}}, catalogue=catalogue)
    assert asyncio.run(snapshot.request(reader, lambda _: h.hardware.cpu.interrupt_rate)) == 42.5


@pytest.mark.parametrize("mutation", ["static_collision", "unknown_path", "undeclared_metric_field", "keyword"])
def test_invalid_component_declarations_fail_before_querying(mutation):
    document = deepcopy(default_catalogue().document)
    spec = document["components"]["cpu"]
    if mutation == "static_collision":
        spec["targets"][0]["identity"]["fabricated"] = "bad"
    elif mutation == "unknown_path":
        spec["targets"][0]["path"] = "hardware.unknown"
    elif mutation == "keyword":
        spec["fields"]["in"] = {"metric": "user"}
    else:
        spec["fields"]["untyped"] = {"metric": "user"}
    with pytest.raises(ValueError):
        compile_catalogue(document)


def test_exact_metric_values_quoted_labels_ranges_duplicates_and_invalid_fragments():
    metrics = parse_metrics("'large number'=144115188075855873B;@~:10;20:;0;999 duplicate=1;;;; duplicate=2;;;; bad=oops;;;; broken")
    assert metrics["large number"].value == Decimal(144115188075855873)
    assert metrics["large number"].unit == "B"
    assert not default_catalogue().declaration.check_record("Metric", to_mapping(metrics["large number"]))
    assert metrics["large number"].warning.inverted
    assert metrics["large number"].warning.lower is None
    assert metrics["large number"].critical.upper is None
    with pytest.raises(ValueError, match="ambiguous metric"):
        _ = metrics["duplicate"]
    assert metrics["bad"].value is None and metrics["bad"].issues
    assert metrics.issues == ("unparsed fragment:  broken",)
    assert len(metrics.observations) == 4


def test_unknown_value_and_fractional_memory_do_not_fabricate_zero(monkeypatch):
    metrics = parse_metrics("unknown=U;;;;")
    assert metrics["unknown"].value is None
    snapshot, h = graph([("Memory", "check_mk-mem_linux")])
    reader, _ = response(monkeypatch, {"Memory": {"perf_data": "mem_total=1.5;;;;"}})

    def consume(_):
        value = h.hardware.memory.live
        assert value.mem_total is None
        assert any("non-integral" in issue for issue in value.issues)
        assert value.metrics["Memory"]["mem_total"].value == Decimal("1.5")

    asyncio.run(snapshot.request(reader, consume))


@pytest.mark.parametrize("description,command,key", [
    ("Interface eno1", "check_mk-lnx_if", "eno1"),
    ("Bonding Interface bond0", "check_mk-bonding", "bond0"),
    ("Firewall Interface ix0", "check_mk-pfsense_if", "ix0"),
])
def test_interface_families_project_and_read_current_values_on_every_access(monkeypatch, description, command, key):
    snapshot, host = graph([(description, command)])
    coverage = snapshot.component_report.coverage["interface"]
    assert (coverage.selected, coverage.matched, coverage.unmatched) == (1, 1, 0)
    readings = {description: {"perf_data": "in=100;;;; out=200;;;;", "plugin_output": "first"}}
    reader, calls = response(monkeypatch, readings)
    endpoint = host.network.monitored_interfaces[key]

    def consume(_):
        first = endpoint.status_text
        readings[description]["plugin_output"] = "second"
        return first, endpoint.status_text

    assert asyncio.run(snapshot.request(reader, consume)) == ("first", "second")
    assert len(calls) == 2
    assert not snapshot.component_report.gaps


def test_declared_command_with_unknown_description_is_visible_in_final_report(caplog):
    import logging

    from nerdush.topology2.dump import runs_report

    with caplog.at_level(logging.INFO):
        snapshot, host = graph([("Unexpected bonding format", "check_mk-bonding")])
    assert "Unexpected bonding format" in host.services
    assert not host.network.monitored_interfaces
    coverage = snapshot.component_report.coverage["interface"]
    assert (coverage.selected, coverage.matched, coverage.unmatched) == (1, 0, 1)
    gap = runs_report(snapshot)["components"]["gaps"][0]
    assert gap["host"] == "node" and gap["component"] == "interface"
    assert gap["service"] == "Unexpected bonding format"
    assert "component_unmatched=1" in caplog.text
