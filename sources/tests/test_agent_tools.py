import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nerdush.agent.tools import build_agent_tools
from nerdush.tool_runtime import (
    set_tool_request_evidence_requirements,
    set_tool_request_language,
    tool_call_origin,
    tool_request_scope,
)


# Regression case: agent registers capability facade and runtime adapters.
def test_agent_registers_capability_facade_and_runtime_adapters() -> None:
    from nerdush.agent.tools import INTERNAL_RUNTIME_TOOL_NAMES

    tools = build_agent_tools(
        topology=object(),
        incidents=object(),
        models=object(),
    )
    names = {item.name for item in tools}

    assert {
        "inspect_infrastructure",
        "query_infrastructure",
        "run_network_diagnostics",
        "search_operational_knowledge",
    } <= names
    assert {"get_host_context", "get_problem_services"} <= names
    assert {"get_host_context", "get_problem_services"} <= INTERNAL_RUNTIME_TOOL_NAMES


# Regression case: evidence projection reuses full request local collector payload.
def test_evidence_projection_reuses_full_request_local_collector_payload() -> None:
    topology = SimpleNamespace(
        host_context=AsyncMock(
            return_value={
                "found": True,
                "host": {"name": "worker4-hpc", "state_name": "UP"},
                "services": [
                    {
                        "host_name": "worker4-hpc",
                        "description": "Memory",
                        "state_name": "OK",
                        "plugin_output": "memory is healthy",
                        "perf_data": ("mem_used_percent=5.58;;;; swap_total=0;;;;"),
                    }
                ],
                "children": [],
            }
        )
    )
    tools = build_agent_tools(
        topology=topology,
        incidents=object(),
        models=object(),
    )
    collector = next(item for item in tools if item.name == "get_host_context")
    broker = next(item for item in tools if item.name == "query_infrastructure")
    path = "checkmk.services[Memory].metrics[mem_used_percent].value"

    with tool_request_scope("evidence-reuse"):
        asyncio.run(collector.ainvoke({"host": "worker4-hpc"}))
        payload = asyncio.run(
            broker.ainvoke(
                {
                    "operation": "evidence",
                    "targets": "worker4-hpc",
                    "fields": path,
                }
            )
        )

    result = json.loads(payload)
    leaf = result["records"]["worker4-hpc"][path]
    assert leaf["status"] == "present"
    assert leaf["value"] == 5.58
    assert leaf["unit"] == "percent"
    assert leaf["provenance"][0]["evidence_id"] == "E1"
    topology.host_context.assert_awaited_once_with(host="worker4-hpc")


# Regression case: evidence projection rejects unknown paths before collection.
def test_evidence_projection_rejects_unknown_paths_before_collection() -> None:
    topology = SimpleNamespace(host_context=AsyncMock())
    tools = build_agent_tools(
        topology=topology,
        incidents=object(),
        models=object(),
    )
    broker = next(item for item in tools if item.name == "query_infrastructure")

    payload = asyncio.run(
        broker.ainvoke(
            {
                "operation": "evidence",
                "targets": "worker4-hpc",
                "fields": "checkmk.unknown.value",
            }
        )
    )

    result = json.loads(payload)
    assert result["error"] == "invalid_evidence_request"
    topology.host_context.assert_not_awaited()


# Regression case: compare routes registered checkmk paths through symmetric projection.
def test_compare_routes_registered_checkmk_paths_through_symmetric_projection() -> None:
    # Set up the test scenario for host context.
    async def host_context(*, host: str) -> dict:
        values = {"worker4-hpc": 5.58, "worker10-hpc": 6.215185}
        return {
            "found": True,
            "host": {"name": host, "state_name": "UP"},
            "services": [
                {
                    "host_name": host,
                    "description": "Memory",
                    "state_name": "OK",
                    "plugin_output": "memory is healthy",
                    "perf_data": f"mem_used_percent={values[host]};;;;",
                }
            ],
            "children": [],
        }

    topology = SimpleNamespace(host_context=AsyncMock(side_effect=host_context))
    tools = build_agent_tools(
        topology=topology,
        incidents=object(),
        models=object(),
    )
    broker = next(item for item in tools if item.name == "query_infrastructure")
    path = "checkmk.services[Memory].metrics[mem_used_percent].value"

    with tool_request_scope("evidence-compare"):
        payload = asyncio.run(
            broker.ainvoke(
                {
                    "operation": "compare",
                    "targets": "worker4-hpc,worker10-hpc",
                    "fields": path,
                }
            )
        )

    result = json.loads(payload)
    assert result["coverage"]["symmetric"] is True
    assert result["records"]["worker4-hpc"][path]["value"] == 5.58
    assert result["records"]["worker10-hpc"][path]["value"] == 6.215185
    assert (
        result["records"]["worker4-hpc"][path]["provenance"][0]["evidence_id"]
        != result["records"]["worker10-hpc"][path]["provenance"][0]["evidence_id"]
    )
    assert topology.host_context.await_count == 2


# Regression case: agent exposes network discovery when configured.
def test_agent_exposes_network_discovery_when_configured() -> None:
    tools = build_agent_tools(
        topology=object(),
        incidents=object(),
        models=object(),
        network_discovery=object(),
    )
    names = {item.name for item in tools}

    assert "discover_network_hosts" in names


# Regression case: agent exposes cached read only junos tools.
def test_agent_exposes_cached_read_only_junos_tools() -> None:
    netconf = SimpleNamespace(
        query=AsyncMock(
            return_value={
                "host": "qfx01",
                "operation": "environment",
                "cache_hit": False,
                "data": {"environment-information": {}},
            }
        )
    )
    tools = build_agent_tools(
        topology=object(),
        incidents=object(),
        models=object(),
        juniper_netconf=netconf,
    )
    names = {item.name for item in tools}
    assert {
        "get_junos_system",
        "get_junos_chassis",
        "get_junos_interfaces",
        "get_junos_diagnostics",
        "get_junos_committed_config",
    }.issubset(names)

    diagnostic = next(item for item in tools if item.name == "get_junos_diagnostics")
    payload = asyncio.run(
        diagnostic.ainvoke(
            {
                "host": "qfx01",
                "diagnostic": "environment",
                "selector": "",
                "table": "inet.0",
            }
        )
    )
    assert json.loads(payload)["operation"] == "environment"
    netconf.query.assert_awaited_once_with(
        "qfx01",
        "environment",
        selector="",
        table="inet.0",
        force_refresh=False,
    )


# Regression case: junos operational failure does not abort agent tool loop.
def test_junos_operational_failure_does_not_abort_agent_tool_loop() -> None:
    netconf = SimpleNamespace(
        query=AsyncMock(side_effect=RuntimeError("device failed"))
    )
    tools = build_agent_tools(
        topology=object(),
        incidents=object(),
        models=object(),
        juniper_netconf=netconf,
    )
    diagnostic = next(item for item in tools if item.name == "get_junos_diagnostics")

    payload = asyncio.run(
        diagnostic.ainvoke(
            {
                "host": "qfx01",
                "diagnostic": "environment",
                "selector": "",
                "table": "inet.0",
            }
        )
    )
    result = json.loads(payload)

    assert result == {
        "error": "tool_execution_failed",
        "tool": "get_junos_diagnostics",
        "error_type": "RuntimeError",
        "retryable": False,
    }


# Regression case: agent exposes cached read only linux tools.
def test_agent_exposes_cached_read_only_linux_tools() -> None:
    linux_proc = SimpleNamespace(
        query=AsyncMock(
            return_value={
                "host": "node1",
                "operation": "pressure",
                "cache_hit": False,
                "data": {"cpu": {"some": {"avg10": 0.1}}},
            }
        )
    )
    tools = build_agent_tools(
        topology=object(),
        incidents=object(),
        models=object(),
        linux_proc=linux_proc,
    )
    names = {item.name for item in tools}
    assert {
        "get_linux_system",
        "get_linux_hardware",
        "get_linux_interfaces",
        "get_linux_storage",
        "get_linux_diagnostics",
        "search_linux_log_anomalies",
    }.issubset(names)
    log_search = next(
        item for item in tools if item.name == "search_linux_log_anomalies"
    )
    assert "regex" in log_search.args

    diagnostic = next(item for item in tools if item.name == "get_linux_diagnostics")
    payload = asyncio.run(
        diagnostic.ainvoke({"host": "node1", "diagnostic": "pressure"})
    )
    assert json.loads(payload)["operation"] == "pressure"
    linux_proc.query.assert_awaited_once_with("node1", "pressure", force_refresh=False)


# Regression case: linux tool joins verified topology aliases to inventory.
def test_linux_tool_joins_verified_topology_aliases_to_inventory() -> None:
    linux_proc = SimpleNamespace(query=AsyncMock(return_value={"data": {}}))
    repository = SimpleNamespace(
        resolve_host_identity=AsyncMock(
            return_value={
                "status": "verified",
                "platform_family": "linux",
                "canonical_name": "worker4-hpc",
                "locators": {
                    "inventory_host": "worker4-hpc",
                    "address": "192.168.72.4",
                },
                "identity": {
                    "aliases": ["worker4", "worker4.hpc.ocp4.internal"],
                    "ipv4": ["192.168.21.4", "192.168.72.4"],
                },
            }
        )
    )
    tools = build_agent_tools(
        topology=object(),
        incidents=object(),
        models=object(),
        topology_repository=repository,
        linux_proc=linux_proc,
    )
    logs = next(item for item in tools if item.name == "search_linux_log_anomalies")

    asyncio.run(logs.ainvoke({"host": "worker4-hpc", "since_minutes": 60}))

    call = linux_proc.query.await_args
    assert call.args[:2] == ("worker4-hpc", "log_anomalies")
    assert "worker4" in call.kwargs["aliases"]
    assert "192.168.21.4" in call.kwargs["aliases"]


# Regression case: identical model broker call is stopped before reexecution.
def test_identical_model_broker_call_is_stopped_before_reexecution() -> None:
    topology = SimpleNamespace(monitoring_summary=AsyncMock(return_value={"hosts": {}}))
    tools = build_agent_tools(
        topology=topology,
        incidents=object(),
        models=object(),
    )
    broker = next(item for item in tools if item.name == "query_infrastructure")
    with tool_request_scope(
        "budget",
        max_model_tool_calls=6,
        max_identical_model_tool_calls=1,
    ):
        asyncio.run(broker.ainvoke({"operation": "monitoring_overview"}))
        second = json.loads(
            asyncio.run(broker.ainvoke({"operation": "monitoring_overview"}))
        )

    assert second["error"] == "identical_model_tool_call_limit"
    assert second["stop_tool_calls"] is True


# Regression case: fleet evidence aggregates every monitored host once.
def test_fleet_evidence_aggregates_every_monitored_host_once() -> None:
    hosts = {
        "worker4-hpc": 5.58,
        "worker10-hpc": 6.21,
    }
    topology = SimpleNamespace(
        inventory_snapshot=AsyncMock(return_value={"hosts": [{"name": name} for name in hosts]}),
        host_context=AsyncMock(
            side_effect=lambda host: {
                "found": True,
                "host": {"name": host, "state_name": "UP"},
                "services": [
                    {
                        "description": "Memory",
                        "perf_data": f"mem_used_percent={hosts[host]}%;80;90;0;100",
                    }
                ],
            }
        )
    )
    repository = SimpleNamespace(
        resolve_host_identity=AsyncMock(
            side_effect=lambda host: {
                "status": "verified",
                "platform_family": "linux",
                "canonical_name": host,
                "locators": {"checkmk_host": host},
            }
        ),
    )
    tools = build_agent_tools(
        topology=topology,
        incidents=object(),
        models=object(),
        topology_repository=repository,
    )
    broker = next(item for item in tools if item.name == "query_infrastructure")

    with tool_request_scope("fleet"):
        result = json.loads(
            asyncio.run(
                broker.ainvoke(
                    {
                        "operation": "fleet_evidence",
                        "fields": "checkmk.host.state,checkmk.resources.summary",
                    }
                )
            )
        )

    assert "targets" in result, result
    assert result["targets"] == ["worker10-hpc", "worker4-hpc"]
    assert result["fleet_coverage"] == {
        "inventory_complete": True,
        "inventory_hosts": 2,
        "monitored_hosts": 2,
        "returned_hosts": 2,
        "offset": 0,
        "limit": 500,
    }
    assert topology.host_context.await_count == 2


# Regression case: today log window uses configured local midnight and all events.
def test_today_log_window_uses_configured_local_midnight_and_all_events() -> None:
    linux_proc = SimpleNamespace(
        settings=SimpleNamespace(discovery_schedule_timezone="Asia/Jerusalem"),
        query=AsyncMock(return_value={"data": {"events": []}}),
    )
    repository = SimpleNamespace(
        resolve_host_identity=AsyncMock(
            return_value={
                "status": "verified",
                "platform_family": "linux",
                "canonical_name": "worker4-hpc",
                "locators": {
                    "inventory_host": "worker4",
                    "address": "192.168.21.4",
                },
                "identity": {
                    "aliases": ["worker4"],
                    "ipv4": ["192.168.21.4"],
                },
            }
        ),
    )
    tools = build_agent_tools(
        topology=object(),
        incidents=object(),
        models=object(),
        topology_repository=repository,
        linux_proc=linux_proc,
    )
    inspect = next(item for item in tools if item.name == "inspect_infrastructure")

    with tool_call_origin("action-dsl"), tool_request_scope("today-logs"):
        result = json.loads(
            asyncio.run(
                inspect.ainvoke(
                    {
                        "targets": "worker4-hpc",
                        "sections": "logs",
                        "time_window": "today",
                        "log_mode": "all",
                    }
                )
            )
        )

    assert result["time_window"]["kind"] == "today"
    assert result["time_window"]["timezone"] == "Asia/Jerusalem"
    assert 1 <= result["time_window"]["minutes"] <= 1440
    selector = json.loads(linux_proc.query.await_args.kwargs["selector"])
    assert selector["since_minutes"] == result["time_window"]["minutes"]
    assert selector["include_all"] is True


# Regression case: agent exposes normalized pfsense config tool.
def test_agent_exposes_normalized_pfsense_config_tool() -> None:
    pfsense = SimpleNamespace(
        query=AsyncMock(
            return_value={
                "host": "pf01",
                "section": "haproxy",
                "cache_hit": True,
                "data": {"frontends": []},
            }
        )
    )
    tools = build_agent_tools(
        topology=object(),
        incidents=object(),
        models=object(),
        pfsense_config=pfsense,
    )
    config = next(item for item in tools if item.name == "get_pfsense_config")
    payload = asyncio.run(
        config.ainvoke({"host": "pf01", "section": "haproxy", "selector": "api"})
    )

    assert json.loads(payload)["section"] == "haproxy"
    pfsense.query.assert_awaited_once_with(
        "pf01", "haproxy", selector="api", force_refresh=False
    )


# Regression case: pfsense tool returns inventory locator error without awaiting dict.
def test_pfsense_tool_returns_inventory_locator_error_without_awaiting_dict() -> None:
    pfsense = SimpleNamespace(query=AsyncMock())
    repository = SimpleNamespace(
        resolve_host_identity=AsyncMock(
            return_value={
                "status": "verified",
                "platform_family": "linux",
                "canonical_name": "pf01",
                "locators": {"inventory_host": ""},
            }
        )
    )
    tools = build_agent_tools(
        topology=object(),
        incidents=object(),
        models=object(),
        topology_repository=repository,
        pfsense_config=pfsense,
    )
    config = next(item for item in tools if item.name == "get_pfsense_config")

    payload = asyncio.run(config.ainvoke({"host": "pf01", "section": "summary"}))

    assert json.loads(payload) == {
        "error": "inventory_locator_unavailable",
        "canonical_host": "pf01",
    }
    pfsense.query.assert_not_awaited()


# Regression case: agent exposes bounded network probe tool.
def test_agent_exposes_bounded_network_probe_tool() -> None:
    network_probes = SimpleNamespace(
        query=AsyncMock(
            return_value={
                "source": "monitoring",
                "target": "192.0.2.10",
                "probe": "ping",
                "success": True,
            }
        )
    )
    tools = build_agent_tools(
        topology=object(),
        incidents=object(),
        models=object(),
        network_probes=network_probes,
    )
    network_probe = next(item for item in tools if item.name == "run_network_probe")
    payload = asyncio.run(
        network_probe.ainvoke({"target": "192.0.2.10", "probe": "ping"})
    )
    assert json.loads(payload)["success"] is True
    network_probes.query.assert_awaited_once_with(
        "192.0.2.10",
        "ping",
        source="monitoring",
        port=0,
        path="/",
        scheme="https",
        count=4,
        force_refresh=False,
    )


# Regression case: runtime evidence origin keeps tool payload internal.
def test_runtime_evidence_origin_keeps_tool_payload_internal() -> None:
    topology = SimpleNamespace(
        host_context=AsyncMock(return_value={"host": "node3", "state": "UP"})
    )
    tools = build_agent_tools(
        topology=topology,
        incidents=object(),
        models=object(),
    )
    get_host_context = next(item for item in tools if item.name == "get_host_context")

    with tool_request_scope("request-runtime-evidence") as state:
        with tool_call_origin("runtime-evidence"):
            asyncio.run(get_host_context.ainvoke({"host": "node3"}))

        entry = next(iter(state.entries.values()))
        assert entry.name == "get_host_context"
        assert entry.visible_to_model is False
        assert entry.evidence_kind == "raw"


# Regression case: confirmed incident tool maps query to repository query text.
def test_confirmed_incident_tool_maps_query_to_repository_query_text() -> None:
    match = SimpleNamespace(as_dict=lambda: {"incident_id": "incident-1"})
    incidents = SimpleNamespace(search=AsyncMock(return_value=[match]))
    tools = build_agent_tools(
        topology=object(),
        incidents=incidents,
        models=object(),
    )
    tool = next(item for item in tools if item.name == "search_confirmed_incidents")

    asyncio.run(
        tool.ainvoke(
            {
                "query": "memory pressure",
                "host": "node2",
                "service": "Memory",
                "limit": 20,
            }
        )
    )

    incidents.search.assert_awaited_once_with(
        query_text="memory pressure",
        host="node2",
        service="Memory",
        limit=10,
    )


# Regression case: inspection routes zfs dataset requests to live linux collector.
def test_inspection_routes_zfs_dataset_requests_to_live_linux_collector() -> None:
    linux_proc = SimpleNamespace(
        query=AsyncMock(return_value={"host": "node2", "operation": "zfs", "data": {}})
    )
    repository = SimpleNamespace(
        resolve_host_identity=AsyncMock(
            return_value={
                "status": "verified",
                "platform_family": "linux",
                "canonical_name": "node2",
                "locators": {"inventory_host": "node2", "address": "192.0.2.11"},
                "identity": {"aliases": [], "ipv4": ["192.0.2.11"]},
            }
        ),
    )
    tools = build_agent_tools(
        topology=object(),
        incidents=object(),
        models=object(),
        topology_repository=repository,
        linux_proc=linux_proc,
    )
    inspect = next(item for item in tools if item.name == "inspect_infrastructure")

    with tool_request_scope("zfs-inspect"):
        asyncio.run(
            inspect.ainvoke(
                {"targets": "node2", "sections": "zfs", "selector": "datasets"}
            )
        )

    call = linux_proc.query.await_args
    assert call.args[:2] == ("node2", "zfs")
    assert json.loads(call.kwargs["selector"]) == {
        "limit": 0,
        "offset": 0,
        "pool": "",
        "view": "datasets",
    }


# Regression case: inspection maps zpool options to pool properties.
def test_inspection_maps_zpool_options_to_pool_properties() -> None:
    linux_proc = SimpleNamespace(
        query=AsyncMock(return_value={"host": "node2", "operation": "zfs", "data": {}})
    )
    repository = SimpleNamespace(
        resolve_host_identity=AsyncMock(
            return_value={
                "status": "verified",
                "platform_family": "linux",
                "canonical_name": "node2",
                "locators": {"inventory_host": "node2", "address": "192.0.2.11"},
                "identity": {"aliases": [], "ipv4": ["192.0.2.11"]},
            }
        ),
    )
    tools = build_agent_tools(
        topology=object(),
        incidents=object(),
        models=object(),
        topology_repository=repository,
        linux_proc=linux_proc,
    )
    inspect = next(item for item in tools if item.name == "inspect_infrastructure")

    with tool_request_scope("zpool-options"):
        asyncio.run(
            inspect.ainvoke(
                {"targets": "node2", "sections": "zfs", "selector": "zpool options"}
            )
        )

    selector = json.loads(linux_proc.query.await_args.kwargs["selector"])
    assert selector["view"] == "pool_properties"



# Regression case: inspection collects live evidence for volatile linux sections.
def test_inspection_collects_live_evidence_for_volatile_linux_sections() -> None:
    linux_proc = SimpleNamespace(
        query=AsyncMock(return_value={"host": "node2", "cache_hit": False, "data": {}})
    )
    repository = SimpleNamespace(
        resolve_host_identity=AsyncMock(
            return_value={
                "status": "verified",
                "platform_family": "linux",
                "canonical_name": "node2",
                "locators": {"inventory_host": "node2", "address": "192.0.2.11"},
                "identity": {"aliases": [], "ipv4": ["192.0.2.11"]},
            }
        ),
    )
    tools = build_agent_tools(
        topology=object(),
        incidents=object(),
        models=object(),
        topology_repository=repository,
        linux_proc=linux_proc,
    )
    inspect = next(item for item in tools if item.name == "inspect_infrastructure")

    with tool_request_scope("live-sections"):
        payload = asyncio.run(
            inspect.ainvoke(
                {"targets": "node2", "sections": "os,interfaces,storage,zfs"}
            )
        )

    result = json.loads(payload)
    record = result["records"][0]
    assert result["coverage"]["complete"] is True
    assert set(record["coverage"]["live_sections"]) >= {
        "os",
        "interfaces",
        "storage",
        "zfs",
    }
    assert {call.args[1] for call in linux_proc.query.await_args_list} == {
        "system",
        "network",
        "storage",
        "zfs",
    }
    assert "os_inventory" not in record["sections"]
    assert "storage_inventory" not in record["sections"]



# Regression case: inspection mandates zfs live evidence when static section is
# insufficient.
def test_inspection_mandates_zfs_live_evidence_when_static_section_is_insufficient() -> None:
    linux_proc = SimpleNamespace(
        query=AsyncMock(return_value={"host": "node2", "operation": "zfs", "data": {}})
    )
    repository = SimpleNamespace(
        resolve_host_identity=AsyncMock(
            return_value={
                "status": "verified",
                "platform_family": "linux",
                "canonical_name": "node2",
                "locators": {"inventory_host": "node2", "address": "192.0.2.11"},
                "identity": {"aliases": [], "ipv4": ["192.0.2.11"]},
            }
        ),
    )

    tools = build_agent_tools(
        topology=object(),
        incidents=object(),
        models=object(),
        topology_repository=repository,
        linux_proc=linux_proc,
    )
    inspect = next(item for item in tools if item.name == "inspect_infrastructure")

    with tool_request_scope("mandatory-zfs"):
        set_tool_request_language("en")
        set_tool_request_evidence_requirements(
            {
                "data_paths": ["zfs.pool_properties"],
                "sections": ["zfs"],
            }
        )
        payload = asyncio.run(
            inspect.ainvoke(
                {"targets": "node2", "sections": "hardware", "selector": "zpool options"}
            )
        )

    result = json.loads(payload)
    assert "zfs" in result["requested_sections"]
    assert linux_proc.query.await_args.args[:2] == ("node2", "zfs")
    assert json.loads(linux_proc.query.await_args.kwargs["selector"])["view"] == (
        "pool_properties"
    )
