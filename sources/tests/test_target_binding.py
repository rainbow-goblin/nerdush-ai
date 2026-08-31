from __future__ import annotations

import asyncio
import json

from nerdush.agent.service import AgentService
from nerdush.agent.tools import _execute_tool
from nerdush.config import ToolLoggingSettings
from nerdush.tool_runtime import (
    bind_target,
    current_target_binding,
    remember_entry,
    tool_request_scope,
)
from nerdush.topology.repository import TopologyRepository


def test_implicit_physical_target_request_is_detected() -> None:
    assert AgentService._requires_implicit_physical_linux_target(
        "выбери любой hardware, not virtual"
    )
    assert AgentService._requires_implicit_physical_linux_target(
        "choose any non-virtual host"
    )
    assert not AgentService._requires_implicit_physical_linux_target(
        "show all virtual hosts"
    )


def test_linux_tool_rejects_substituted_host_after_target_binding() -> None:
    called = False

    async def operation() -> dict:
        nonlocal called
        called = True
        return {"unexpected": True}

    async def exercise() -> dict:
        with tool_request_scope("request-binding"):
            bind_target(canonical_host="worker1-hpc", execution_host="worker1-hpc")
            payload = await _execute_tool(
                "search_linux_log_anomalies",
                {"host": "192.168.72.1"},
                operation,
                ToolLoggingSettings(enabled=False),
                "compact",
            )
        return json.loads(payload)

    result = asyncio.run(exercise())
    assert result["error"] == "target_binding_violation"
    assert result["requested_host"] == "192.168.72.1"
    assert result["bound_host"] == "worker1-hpc"
    assert not called


def test_physical_linux_selector_uses_inventory_execution_identity() -> None:
    class RepositoryFixture:
        async def _hardware_index(self):
            return [
                {"id": "guest", "name": "a-guest"},
                {"id": "physical", "name": "z-physical"},
            ]

        async def _hardware_document(self, node_id: str):
            if node_id == "guest":
                return {
                    "source": "ansible_setup",
                    "collector_host": "guest-linux",
                    "host": {"id": "guest", "name": "a-guest"},
                    "facts": {
                        "ansible_system": "Linux",
                        "ansible_virtualization_role": "guest",
                    },
                }
            return {
                "source": "ansible_setup",
                "collector_host": "worker1-hpc",
                "observed_at": "2026-08-31T00:00:00Z",
                "host": {
                    "id": "physical",
                    "name": "z-physical",
                    "address": "192.168.72.10",
                    "aliases": ["worker1-hpc"],
                },
                "facts": {
                    "ansible_system": "Linux",
                    "ansible_virtualization_role": "host",
                },
            }

    result = asyncio.run(
        TopologyRepository.select_physical_linux_host(
            RepositoryFixture(), ["worker1-hpc"]
        )
    )

    assert result["selected"]["canonical_host"] == "z-physical"
    assert result["selected"]["execution_host"] == "worker1-hpc"
    assert result["candidate_count"] == 1
    assert result["rejected"]["virtual_guest"] == 1


def test_runtime_selection_binds_exact_execution_host() -> None:
    service = AgentService.__new__(AgentService)
    service._tools_by_name = {"select_physical_linux_host": object()}

    async def invoke(name, arguments, *, origin):
        assert name == "select_physical_linux_host"
        assert arguments == {}
        assert origin == "runtime-target-selection"
        remember_entry(
            name=name,
            arguments=arguments,
            payload=json.dumps(
                {
                    "selected": {
                        "canonical_host": "worker1-hpc",
                        "execution_host": "worker1-hpc",
                        "address": "192.168.72.10",
                        "inventory_id": "host:worker1-hpc",
                    },
                    "selection": "stable_canonical_host_order",
                }
            ),
            payload_chars=1,
            baseline_chars=1,
            encoding="json",
            visible_to_model=True,
        )

    service._invoke_retryable_tool = invoke

    async def exercise() -> dict:
        with tool_request_scope("request-selection"):
            result = await service._select_tool_target_node({})
            assert current_target_binding() == {
                "canonical_host": "worker1-hpc",
                "execution_host": "worker1-hpc",
            }
            return result

    result = asyncio.run(exercise())
    assert result["tool_target"]["status"] == "verified"
    assert result["tool_target"]["execution_host"] == "worker1-hpc"
