"""Exercise configurable row diagnostics on actual collection/build paths."""

import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from typing import get_args

import pytest
import yaml
from nerdush.config import (
    LoggingSettings,
    Topology2LogComponent,
    Topology2LoggingSettings,
)
from nerdush.logging_config import configure_topology2_logging
from nerdush.topology2 import diagnostics
from nerdush.topology2.build import build
from nerdush.topology2.collectors import host_ports
from nerdush.topology2.inventory import disks, memory, network
from nerdush.topology2.sources import RawData
from pydantic import ValidationError


@pytest.fixture(autouse=True)
def restore_logging():
    """Keep global logging options/levels from leaking into unrelated tests."""

    loggers = [logging.getLogger("nerdush.topology2"), *(
        logging.getLogger(f"nerdush.topology2.{name}") for name in get_args(Topology2LogComponent)
    )]
    previous = [(logger, logger.level) for logger in loggers]
    options = diagnostics._options
    yield
    for logger, level in previous:
        logger.setLevel(level)
    diagnostics._options = options


def _tree(interfaces=(), dimms=(), addresses=(), routes=(), lldp=(), disk_rows=()):
    """Provide declared Checkmk subtrees, with no infrastructure access."""

    def table(rows):
        return {"Table": {"Rows": list(rows)}}

    return {"Nodes": {
        "hardware": {"Nodes": {
            "system": {"Attributes": {"Pairs": {"uuid": "00000000-0000-0000-0000-000000000001"}}},
            "memory": {"Nodes": {"arrays": {"Nodes": {"devices": table(dimms)}}}},
            "storage": {"Nodes": {"disks": table(disk_rows)}},
        }},
        "networking": {"Nodes": {
            "interfaces": table(interfaces), "addresses": table(addresses), "routes": table(routes),
            "lldp_cache": {"Nodes": {"neighbors": table(lldp)}},
        }},
    }}


def _raw(tree):
    """Register the fixture host through the normal build pipeline."""

    return RawData(hosts={"node": {"labels": {"cmk/os_family": "linux"}}}, inventory={"node": tree})


@pytest.mark.parametrize("overrides", [
    {"level": "VERBOSE"}, {"components": {"inventroy": "DEBUG"}},
    {"components": {"inventory": "VERBOSE"}}, {"max_value_chars": 0},
    {"max_value_chars": 10_001}, {"row_detail": True},
])
def test_invalid_debug_configuration_is_rejected(overrides):
    with pytest.raises(ValidationError):
        Topology2LoggingSettings(**overrides)


def test_old_logging_configuration_receives_topology2_defaults():
    settings = LoggingSettings(level="INFO")
    assert settings.topology2.row_details and not settings.topology2.row_values
    assert settings.topology2.components["inventory"] == "DEBUG"


def test_runtime_yaml_component_overrides_are_validated_and_applied():
    data = yaml.safe_load((Path(__file__).parents[1] / "config.yml").read_text())
    settings = LoggingSettings.model_validate(data["logging"])
    configured = data["logging"]["topology2"]
    assert settings.topology2.components == configured["components"]
    assert settings.topology2.row_details == configured["row_details"]
    assert settings.topology2.accepted_rows == configured["accepted_rows"]
    configure_topology2_logging(settings.topology2)
    for name, level in configured["components"].items():
        assert logging.getLogger(f"nerdush.topology2.{name}").getEffectiveLevel() == logging._nameToLevel[level]


def test_component_debug_works_with_root_info_without_enabling_other_debug(caplog):
    caplog.set_level(logging.INFO)
    caplog.handler.setLevel(logging.DEBUG)
    configure_topology2_logging(Topology2LoggingSettings(components={"build": "DEBUG"}))
    build(_raw(_tree()))
    logging.getLogger("nerdush.unrelated").debug("UNRELATED_DEBUG")
    assert "host classified host=node" in caplog.text
    assert "UNRELATED_DEBUG" not in caplog.text
    assert logging.getLogger().level == logging.INFO


def test_reconfiguration_clears_previous_component_overrides():
    configure_topology2_logging(Topology2LoggingSettings())
    assert logging.getLogger("nerdush.topology2.inventory").getEffectiveLevel() == logging.DEBUG
    configure_topology2_logging(Topology2LoggingSettings(level="WARNING", components={}))
    assert logging.getLogger("nerdush.topology2.inventory").getEffectiveLevel() == logging.WARNING


def test_dimm_diagnostics_identify_host_row_locator_and_missing_fields(caplog):
    configure_topology2_logging()
    caplog.set_level(logging.DEBUG)
    tree = _tree(dimms=[{"locator": "DIMM_A1", "size": 1024, "type": "DDR4"}])
    snapshot = build(_raw(tree))
    asset = next(iter(snapshot.hosts))
    run = snapshot.runs[(asset, "memory")]
    assert run.rejected == 0 and "fields absent: form_factor" in run.reason
    assert "host=node" in caplog.text and f"asset={asset}" in caplog.text
    assert 'row=0 key="DIMM_A1"' in caplog.text
    assert "path=hardware.memory source=hardware/memory/arrays/devices" in caplog.text
    assert "outcome=partial code=dimm_accepted" in caplog.text and "form_factor" in caplog.text


def test_dimm_duplicate_locator_has_a_specific_reason(caplog):
    configure_topology2_logging()
    caplog.set_level(logging.DEBUG)
    row = {"locator": "DIMM_A1", "size": 1024, "type": "DDR4", "form_factor": "DIMM"}
    result = memory(_tree(dimms=[row, row]), "hardware/memory")
    assert result.rejected == 0 and len(result.value["modules"]) == 2
    assert "repeated locator" in result.reason and "row=1" in caplog.text
    assert "installed_bytes" not in result.value


def test_duplicate_interface_key_is_explained_in_both_branches():
    rows = [{"name": "eno1", "index": n, "phys_address": f"02:00:00:00:00:0{n}"} for n in (1, 2)]
    tree = _tree(interfaces=rows)
    ports = host_ports(tree, "")
    net = network(tree, "networking")
    assert ports.rejected == net.rejected == 0
    assert set(ports.value) == set(net.value["interfaces"]) == {"eno1/if1", "eno1/if2"}


def test_missing_port_mac_is_optional_and_the_port_survives(caplog):
    configure_topology2_logging(Topology2LoggingSettings(accepted_rows=True))
    caplog.set_level(logging.DEBUG)
    result = host_ports(_tree(interfaces=[{"name": "eno1", "index": 1}]), "")
    assert result.rejected == 0 and "eno1" in result.value
    assert "mac" not in result.value["eno1"]
    assert "code=port_fields" in caplog.text


@pytest.mark.parametrize("mac,condition", [
    ("00:00:00:00:00:00", "zero address"),
    ("ff:ff:ff:ff:ff:ff", "broadcast address"),
    ("01:00:5e:00:00:01", "multicast address"),
    ("malformed", "incomplete or malformed format"),
    (1234, "wrong source type"),
])
def test_invalid_mac_diagnostics_distinguish_conditions_without_source_values(mac, condition):
    result = host_ports(_tree(interfaces=[{"name": "eno1", "index": 1, "phys_address": mac}]), "")
    assert result.rejected == 0 and condition in result.reason
    assert "eno1" in result.value and "mac" not in result.value["eno1"]


def test_address_and_route_reasons_name_the_field_without_echoing_raw_values(caplog):
    configure_topology2_logging()
    caplog.set_level(logging.DEBUG)
    result = network(_tree(addresses=[
        {"type": "ipv4", "device": "eno1", "address": "DO_NOT_LOG_ADDRESS", "prefixlength": 24},
        {"type": "ipv4", "device": "eno1", "address": "192.0.2.1", "prefixlength": 99},
    ], routes=[{"target": "192.0.2.0/24", "device": "eno1", "gateway": "DO_NOT_LOG_GATEWAY"}]), "networking")
    assert result.rejected == 2
    assert result.value["routes"][0]["reported_gateway"] == "DO_NOT_LOG_GATEWAY"
    assert "address is not a valid IP" in result.reason
    assert "prefixlength must be an integer in 0..32" in result.reason
    assert "gateway is not a valid IP" in result.reason
    assert "DO_NOT_LOG" not in caplog.text and "DO_NOT_LOG" not in result.reason


def test_row_detail_switch_suppresses_details_but_keeps_branch_reasons(caplog):
    configure_topology2_logging(Topology2LoggingSettings(row_details=False))
    caplog.set_level(logging.DEBUG)
    snapshot = build(_raw(_tree(dimms=[{"locator": "A1", "size": 1024}])))
    assert any("fields absent:" in r.reason for r in snapshot.runs.values())
    assert "branch incomplete host=node" in caplog.text
    assert "TOPOLOGY2 row decision" not in caplog.text


def test_value_preview_is_opt_in_bounded_and_allow_listed(caplog):
    caplog.set_level(logging.DEBUG)
    row = {"name": "eno1", "index": 1, "phys_address": "NOT_A_MAC_" + "X" * 100,
           "password": "DO_NOT_LOG_PASSWORD", "description": "line1\nline2"}
    configure_topology2_logging()
    host_ports(_tree(interfaces=[row]), "")
    assert "NOT_A_MAC_" not in caplog.text and "value_types" in caplog.text
    caplog.clear()
    configure_topology2_logging(Topology2LoggingSettings(row_values=True, max_value_chars=16))
    host_ports(_tree(interfaces=[row]), "")
    assert '"phys_address": "NOT_A_MAC_XXXXXX"' in caplog.text
    assert "X" * 17 not in caplog.text and "DO_NOT_LOG_PASSWORD" not in caplog.text
    assert "line1\\nline2" in caplog.text


def test_accepted_rows_are_a_separate_verbosity_switch(caplog):
    caplog.set_level(logging.DEBUG)
    tree = _tree(interfaces=[{"name": "eno1", "index": 1, "phys_address": "02:00:00:00:00:01"}])
    configure_topology2_logging()
    host_ports(tree, "")
    assert "TOPOLOGY2 row decision" not in caplog.text
    configure_topology2_logging(Topology2LoggingSettings(accepted_rows=True))
    host_ports(tree, "")
    assert "outcome=accepted code=port_fields" in caplog.text


def test_lldp_reports_multiple_neighbors_and_unresolved_local_port_separately(caplog):
    caplog.set_level(logging.DEBUG)
    configure_topology2_logging()
    tree = _tree(interfaces=[{"name": "eno1", "index": 1, "phys_address": "02:00:00:00:00:01"}], lldp=[
        {"local_port": "1", "neighbor_name": "first"},
        {"local_port": "1", "neighbor_name": "second"},
        {"local_port": "999", "neighbor_name": "third"},
    ])
    snapshot = build(_raw(tree))
    asset = next(iter(snapshot.hosts))
    run = snapshot.runs[(asset, "host_lldp")]
    assert run.rejected == 0
    assert len(snapshot.hosts[asset].network.interfaces["eno1"].lldp_neighbors) == 2
    assert len(snapshot.hosts[asset].network.lldp_unresolved) == 1
    assert "unresolved; observation retained" in run.reason
    assert "code=lldp_local_port_unresolved" in caplog.text
    assert "branch incomplete host=node" in caplog.text and "function=host_lldp" in caplog.text


def test_disk_duplicate_key_is_explained():
    row = {"fsnode": "/dev/sda", "size": 1024}
    result = disks(_tree(disk_rows=[row, row]), "hardware/storage/disks")
    assert result.rejected == 1 and "duplicate device key sda" in result.reason


def test_diagnostic_context_is_isolated_between_threads_and_restored(caplog):
    caplog.set_level(logging.DEBUG)
    configure_topology2_logging()
    barrier = Barrier(2)

    def emit(name):
        with diagnostics.observation(host=name, asset=name, path="hardware.memory"):
            barrier.wait(timeout=5)
            diagnostics.trace("inventory", "hardware/memory", 0, name, "test", "missing field")

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(emit, ["first", "second"]))
    diagnostics.trace("inventory", "hardware/memory", 0, "outside", "test", "missing field")
    messages = [r.getMessage() for r in caplog.records if "row decision" in r.getMessage()]
    assert any('host=first asset=first' in m and 'key="first"' in m for m in messages)
    assert any('host=second asset=second' in m and 'key="second"' in m for m in messages)
    assert 'host=unknown asset=unassigned' in messages[-1]
