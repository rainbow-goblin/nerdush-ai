# Coordinate bounded discovery runs and their topology publication.
# The run lock and heartbeat prevent overlap; checkpointed collector outputs are
# normalized before a generation becomes current.

from __future__ import annotations

import asyncio
import json
import logging
import shlex
import tempfile
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from nerdush.checkmk import TopologyService
from nerdush.config import TopologySettings
from nerdush.network import NetworkDiscoveryService
from nerdush.topology import TopologyNormalizer, TopologyRepository
from nerdush.topology.hardware import (
    build_hardware_documents,
    matched_hardware_collectors,
    sanitize_hardware_facts,
)

from .inventory import (
    parse_inventory_baseline,
    render_inventory,
    write_validated_inventory,
)
from .linux_openssh import inventory_ssh_targets
from .netconf_openssh import collect_inventory_juniper_facts
from .pfsense_config import PfSenseConfigService
from .probes import probe_graph_hosts

logger = logging.getLogger(__name__)


class DiscoveryOrchestrator:
    LOCK_KEY_SUFFIX = "discovery:active"
    HEARTBEAT_KEY_SUFFIX = "discovery:heartbeat"

    # Initialize DiscoveryOrchestrator from the supplied settings and collaborators.
    def __init__(
        self,
        *,
        redis_client: Any,
        topology: TopologyService,
        network: NetworkDiscoveryService,
        repository: TopologyRepository,
        settings: TopologySettings,
    ) -> None:
        self.redis = redis_client
        self.topology = topology
        self.network = network
        self.repository = repository
        self.normalizer = TopologyNormalizer(repository)
        self.settings = settings

    # Build the lock key from the available state.
    @property
    def lock_key(self) -> str:
        return f"{self.settings.redis_prefix}:{self.LOCK_KEY_SUFFIX}"

    # Build the heartbeat key from the available state.
    @property
    def heartbeat_key(self) -> str:
        return f"{self.settings.redis_prefix}:{self.HEARTBEAT_KEY_SUFFIX}"

    async def acquire_run_lock(self, run_id: str) -> list[str]:
        """Acquire the discovery lock, removing only non-live incomplete runs."""
        selected = str(run_id)
        active = await self.redis.get(self.lock_key)
        if active == selected:
            await self.redis.set(
                self.heartbeat_key,
                selected,
                ex=self.settings.discovery_heartbeat_ttl_seconds,
            )
            return []

        if active:
            heartbeat = await self.redis.get(self.heartbeat_key)
            if heartbeat == active:
                raise RuntimeError(f"another discovery run is active: {active}")
            logger.warning(
                "DISCOVERY_STALE_LOCK run_id=%s reason=heartbeat_missing", active
            )
            if await self.redis.get(self.lock_key) == active:
                await self.redis.delete(self.lock_key, self.heartbeat_key)

        removed = await self.repository.cleanup_incomplete_runs()
        if removed:
            logger.warning("DISCOVERY_STALE_RUNS_CLEANED run_ids=%s", ",".join(removed))

        acquired = await self.redis.set(
            self.lock_key,
            selected,
            nx=True,
            ex=self.settings.discovery_lock_ttl_seconds,
        )
        if not acquired:
            active = await self.redis.get(self.lock_key)
            raise RuntimeError(f"another discovery run is active: {active}")
        await self.redis.set(
            self.heartbeat_key,
            selected,
            ex=self.settings.discovery_heartbeat_ttl_seconds,
        )
        return removed

    # Release run lock.
    async def release_run_lock(self, run_id: str) -> None:
        selected = str(run_id)
        if await self.redis.get(self.lock_key) == selected:
            await self.redis.delete(self.lock_key)
        if await self.redis.get(self.heartbeat_key) == selected:
            await self.redis.delete(self.heartbeat_key)

    # Produce maintain heartbeat for discovery observations.
    async def _maintain_heartbeat(self, run_id: str, stop: asyncio.Event) -> None:
        interval = max(1, self.settings.discovery_heartbeat_ttl_seconds // 3)
        while not stop.is_set():
            try:
                await self.redis.set(
                    self.heartbeat_key,
                    run_id,
                    ex=self.settings.discovery_heartbeat_ttl_seconds,
                )
            except Exception:
                logger.exception("DISCOVERY_HEARTBEAT_FAILED run_id=%s", run_id)
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
            except TimeoutError:
                pass

    # Produce checkpoint for discovery observations.
    async def _checkpoint(self, run_id: str, record: dict[str, Any]) -> None:
        await self.repository.save_run(run_id, record)
        logger.info(
            "DISCOVERY_STATUS run_id=%s state=%s steps=%s",
            run_id,
            record.get("state"),
            ",".join(
                f"{name}:{value.get('state')}"
                for name, value in record.get("steps", {}).items()
            ),
        )

    # Coordinate one discovery generation across monitoring, network, and inventory
    # collectors.
    # Checkpoint intermediate work and publish topology only after normalization and
    # validation.
    async def run(
        self,
        *,
        mode: str = "full",
        force: bool = False,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        if mode not in {"quick", "full"}:
            raise ValueError("discovery mode must be quick or full")
        selected_run_id = run_id or str(uuid.uuid4())
        stale_runs_cleaned = await self.acquire_run_lock(selected_run_id)
        record: dict[str, Any] = {
            "run_id": selected_run_id,
            "mode": mode,
            "force": bool(force),
            "state": "running",
            "started_at": _utc_now(),
            "finished_at": None,
            "generation": None,
            "steps": {},
            "errors": [],
        }
        heartbeat_stop = asyncio.Event()
        heartbeat_task = asyncio.create_task(
            self._maintain_heartbeat(selected_run_id, heartbeat_stop)
        )
        try:
            await self._checkpoint(selected_run_id, record)
            logger.info(
                "DISCOVERY_RUN_START run_id=%s mode=%s force=%s stale_runs_cleaned=%s",
                selected_run_id,
                mode,
                force,
                ",".join(stale_runs_cleaned) or "none",
            )
            try:
                record["steps"]["checkmk"] = {"state": "running"}
                await self._checkpoint(selected_run_id, record)
                logger.info(
                    "DISCOVERY_STEP_START run_id=%s step=checkmk", selected_run_id
                )
                checkmk = await self.topology.inventory_snapshot()
                await self.repository.save_observation(
                    selected_run_id, "checkmk", checkmk
                )
                await self.repository.save_state_overlay(
                    {
                        "observed_at": checkmk.get("observed_at"),
                        "hosts": {
                            str(row.get("name")): {
                                "state": row.get("state"),
                                "hard_state": row.get("hard_state"),
                            }
                            for row in checkmk.get("hosts", [])
                        },
                        "services": {
                            f"{row.get('host_name')}::{row.get('description')}": {
                                "state": row.get("state"),
                                "hard_state": row.get("hard_state"),
                            }
                            for row in checkmk.get("services", [])
                        },
                    }
                )
                record["steps"]["checkmk"] = {
                    "state": "completed",
                    "hosts": len(checkmk.get("hosts", [])),
                    "services": len(checkmk.get("services", [])),
                }
                await self._checkpoint(selected_run_id, record)
                logger.info(
                    "DISCOVERY_STEP_COMPLETED run_id=%s step=checkmk",
                    selected_run_id,
                )
            except Exception as exc:
                # No new topology is published without the authoritative source.
                record["steps"]["checkmk"] = {"state": "failed"}
                record["errors"].append(_error("checkmk", exc))
                record["state"] = "failed"
                await self._checkpoint(selected_run_id, record)
                logger.exception(
                    "DISCOVERY_STEP_FAILED run_id=%s step=checkmk", selected_run_id
                )
                return record

            configured_networks = self.network.configured_networks()
            await self.repository.save_observation(
                selected_run_id,
                "network_config",
                {
                    "source": "network_config",
                    "networks": configured_networks,
                },
            )
            record["steps"]["network_config"] = {
                "state": "completed",
                "networks": len(configured_networks),
            }

            nmap: dict[str, Any] | None = None
            try:
                # The fast scan is sufficient for endpoint/service discovery.
                # Detailed host facts come from SNMP, Check_MK Agent, SSH and
                # Juniper NETCONF; full mode must not launch the expensive
                # nmap deep scan.
                stage = "fast"
                record["steps"]["network"] = {"state": "running", "stage": stage}
                await self._checkpoint(selected_run_id, record)
                logger.info(
                    "DISCOVERY_STEP_START run_id=%s step=network stage=%s",
                    selected_run_id,
                    stage,
                )
                nmap = await self.network.discover_nmap(
                    stage=stage, force_refresh=force
                )
                await self.repository.save_observation(selected_run_id, "nmap", nmap)
                record["steps"]["network"] = {
                    "state": "completed",
                    "stage": stage,
                    "networks": len(nmap.get("networks", [])),
                    "hosts": sum(
                        int(item.get("host_count", 0))
                        for item in nmap.get("networks", [])
                    ),
                }
                await self._checkpoint(selected_run_id, record)
                logger.info(
                    "DISCOVERY_STEP_COMPLETED run_id=%s step=network",
                    selected_run_id,
                )
            except Exception as exc:
                record["steps"]["network"] = {"state": "failed"}
                record["errors"].append(_error("network", exc))
                await self._checkpoint(selected_run_id, record)
                logger.exception(
                    "DISCOVERY_STEP_FAILED run_id=%s step=network", selected_run_id
                )

            nvdct_path = Path(self.settings.nvdct_path).expanduser()
            try:
                if nvdct_path.is_file():
                    value = json.loads(nvdct_path.read_text(encoding="utf-8"))
                    if not isinstance(value, dict):
                        raise RuntimeError("NVDCT root is not a JSON object")
                    await self.repository.save_observation(
                        selected_run_id, "nvdct", value
                    )
                    record["steps"]["nvdct"] = {
                        "state": "completed",
                        "objects": len(value.get("objects", {})),
                        "connections": len(value.get("connections", [])),
                    }
                else:
                    record["steps"]["nvdct"] = {
                        "state": "skipped",
                        "reason": "file_not_found",
                        "path": str(nvdct_path),
                    }
            except Exception as exc:
                record["steps"]["nvdct"] = {"state": "failed"}
                record["errors"].append(_error("nvdct", exc))
                logger.exception(
                    "DISCOVERY_STEP_FAILED run_id=%s step=nvdct", selected_run_id
                )

            baseline, disabled = parse_inventory_baseline(
                self.settings.ansible_inventory_baseline
            )
            record["steps"]["inventory_baseline"] = {
                "state": "completed",
                "hosts": len(baseline),
                "disabled": len(disabled),
                "path": self.settings.ansible_inventory_baseline,
            }
            await self.repository.save_observation(
                selected_run_id,
                "ansible_inventory",
                {"hosts": baseline, "disabled": sorted(disabled)},
            )
            source_status = {
                "checkmk": record["steps"].get("checkmk"),
                "network_config": record["steps"].get("network_config"),
                "network": record["steps"].get("network"),
                "nvdct": record["steps"].get("nvdct"),
                "ansible_inventory": record["steps"].get("inventory_baseline"),
            }
            await self.repository.save_observation(
                selected_run_id, "source_status", source_status
            )
            preliminary = await self.normalizer.normalize_run(
                selected_run_id, source_status=source_status
            )
            service_probes: dict[str, dict[str, Any]] = {}
            if self.settings.service_probes_enabled:
                try:
                    record["steps"]["service_probes"] = {"state": "running"}
                    await self._checkpoint(selected_run_id, record)
                    logger.info(
                        "DISCOVERY_STEP_START run_id=%s step=service_probes",
                        selected_run_id,
                    )
                    service_probes, probe_status = await probe_graph_hosts(
                        preliminary,
                        concurrency=self.settings.service_probe_concurrency,
                        timeout_seconds=self.settings.service_probe_timeout_seconds,
                        snmp_enabled=self.settings.snmp_probe_enabled,
                        snmp_community=self.settings.snmp_community,
                        snmp_version=self.settings.snmp_version,
                        snmp_port=self.settings.snmp_port,
                        snmp_retries=self.settings.snmp_probe_retries,
                        checkmk_agent_enabled=(
                            self.settings.checkmk_agent_probe_enabled
                        ),
                        checkmk_agent_port=self.settings.checkmk_agent_port,
                        checkmk_agent_max_bytes=(self.settings.checkmk_agent_max_bytes),
                        netconf_enabled=self.settings.juniper_netconf_enabled,
                        netconf_port=self.settings.juniper_netconf_port,
                    )
                    await self.repository.save_observation(
                        selected_run_id,
                        "service_probes",
                        {"hosts": service_probes},
                    )
                    record["steps"]["service_probes"] = probe_status
                    await self._checkpoint(selected_run_id, record)
                    logger.info(
                        "DISCOVERY_STEP_COMPLETED run_id=%s step=service_probes",
                        selected_run_id,
                    )
                except Exception as exc:
                    record["steps"]["service_probes"] = {"state": "failed"}
                    record["errors"].append(_error("service_probes", exc))
                    await self._checkpoint(selected_run_id, record)
                    logger.exception(
                        "DISCOVERY_STEP_FAILED run_id=%s step=service_probes",
                        selected_run_id,
                    )
            else:
                record["steps"]["service_probes"] = {
                    "state": "skipped",
                    "reason": "disabled",
                }
            source_status["service_probes"] = record["steps"]["service_probes"]
            await self.repository.save_observation(
                selected_run_id, "source_status", source_status
            )
            preliminary = await self.normalizer.normalize_run(
                selected_run_id, source_status=source_status
            )
            inventory_content = render_inventory(
                preliminary,
                baseline,
                disabled,
                juniper_netconf_enabled=self.settings.juniper_netconf_enabled,
                juniper_netconf_user=self.settings.juniper_netconf_user,
                juniper_netconf_port=self.settings.juniper_netconf_port,
                juniper_netconf_private_key_file=(
                    self.settings.juniper_netconf_private_key_file
                ),
            )
            await asyncio.to_thread(
                write_validated_inventory,
                inventory_content,
                output_path=self.settings.runtime_inventory_path,
                lock_path=self.settings.inventory_lock_path,
                ansible_inventory_binary=self.settings.ansible_inventory_binary,
            )
            record["steps"]["inventory"] = {
                "state": "completed",
                "phase": "pre_facts",
                "path": self.settings.runtime_inventory_path,
                "generation": preliminary["generation"],
            }
            await self._checkpoint(selected_run_id, record)

            pfsense_configs: dict[str, dict[str, Any]] = {}
            if mode == "full" and self.settings.pfsense_config_enabled:
                try:
                    record["steps"]["pfsense_config"] = {"state": "running"}
                    await self._checkpoint(selected_run_id, record)
                    collector = PfSenseConfigService(self.redis, self.settings)
                    pfsense_configs, pfsense_status = await collector.collect_all(
                        force_refresh=force
                    )
                    await self.repository.save_observation(
                        selected_run_id,
                        "pfsense_config",
                        {"hosts": pfsense_configs},
                    )
                    record["steps"]["pfsense_config"] = pfsense_status
                except Exception as exc:
                    record["steps"]["pfsense_config"] = {"state": "failed"}
                    record["errors"].append(_error("pfsense_config", exc))
                    logger.exception(
                        "DISCOVERY_STEP_FAILED run_id=%s step=pfsense_config",
                        selected_run_id,
                    )
            else:
                record["steps"]["pfsense_config"] = {
                    "state": "skipped",
                    "reason": "quick_mode_or_disabled",
                }
            source_status["pfsense_config"] = record["steps"]["pfsense_config"]
            facts: dict[str, dict[str, Any]] = {}
            if mode == "full" and self.settings.ansible_facts_enabled:
                try:
                    record["steps"]["ansible_facts"] = {"state": "running"}
                    await self._checkpoint(selected_run_id, record)
                    logger.info(
                        "DISCOVERY_STEP_START run_id=%s step=ansible_facts",
                        selected_run_id,
                    )
                    facts, fact_status = await asyncio.to_thread(
                        _collect_ansible_facts,
                        self.settings.runtime_inventory_path,
                        self.settings.ansible_facts_timeout_seconds,
                        self.settings.ansible_forks,
                        self.settings.ansible_config_path,
                        self.settings.ansible_vault_vars_path,
                        self.settings.ansible_vault_password_file,
                        self.settings.ansible_ssh_password_mechanism,
                        self.settings.ansible_ssh_common_args,
                        self.settings.juniper_netconf_ssh_binary,
                        self.settings.juniper_netconf_ssh_common_args,
                        self.settings.juniper_netconf_timeout_seconds,
                        self.settings.juniper_netconf_discovery_concurrency,
                        self.settings.ansible_gather_subset,
                    )
                    await self.repository.save_observation(
                        selected_run_id,
                        "ansible_facts",
                        {"hosts": sanitize_hardware_facts(facts)},
                    )
                    record["steps"]["ansible_facts"] = fact_status
                    await self._checkpoint(selected_run_id, record)
                    logger.info(
                        "DISCOVERY_STEP_COMPLETED run_id=%s step=ansible_facts state=%s",
                        selected_run_id,
                        fact_status.get("state"),
                    )
                except Exception as exc:
                    record["steps"]["ansible_facts"] = {"state": "failed"}
                    record["errors"].append(_error("ansible_facts", exc))
                    await self._checkpoint(selected_run_id, record)
                    logger.exception(
                        "DISCOVERY_STEP_FAILED run_id=%s step=ansible_facts",
                        selected_run_id,
                    )
            else:
                record["steps"]["ansible_facts"] = {
                    "state": "skipped",
                    "reason": "quick_mode_or_disabled",
                }

            source_status["ansible_facts"] = record["steps"]["ansible_facts"]
            fact_step = record["steps"]["ansible_facts"]
            source_status["openssh_netconf"] = {
                "state": fact_step.get("state", "skipped"),
                "backend": fact_step.get("junos_backend", "openssh-netconf"),
                "hosts_targeted": fact_step.get("junos_hosts_targeted", 0),
                "hosts_ok": fact_step.get("junos_hosts_ok", 0),
                "failures": fact_step.get("junos_failures", 0),
                "collectors": [
                    item
                    for item in fact_step.get("fixed_collectors", [])
                    if str(item).startswith("openssh-netconf:")
                ],
            }
            await self.repository.save_observation(
                selected_run_id, "source_status", source_status
            )
            record["steps"]["normalization"] = {
                "state": "running",
                "phase": "final",
            }
            await self._checkpoint(selected_run_id, record)
            graph = await self.normalizer.normalize_run(
                selected_run_id, source_status=source_status
            )
            record["steps"]["normalization"] = {
                "state": "completed",
                "phase": "final",
                "generation": graph["generation"],
                "sources": sorted(source_status),
            }
            hardware_documents = build_hardware_documents(
                graph,
                facts,
                observed_at=_utc_now(),
            )
            await self.repository.save_hardware_inventory(
                str(graph["generation"]),
                hardware_documents,
            )
            host_services = _services_by_host(checkmk)
            await self.repository.save_host_services(
                str(graph["generation"]),
                host_services,
            )
            record["steps"]["hardware_inventory"] = {
                "state": "completed",
                "generation": graph["generation"],
                "facts_received": len(facts),
                "hosts": len(hardware_documents),
                "unmapped": sorted(
                    set(facts) - matched_hardware_collectors(hardware_documents)
                ),
                "full_facts": True,
                "secrets_redacted": True,
            }
            canonical_hosts = [
                node
                for node in graph.get("nodes", [])
                if isinstance(node, Mapping) and node.get("type") == "host"
            ]
            logical_objects = [
                node
                for node in graph.get("nodes", [])
                if isinstance(node, Mapping)
                and node.get("type") == "logical_object"
            ]
            checkmk_machine_hosts = sum(
                1
                for node in canonical_hosts
                if "checkmk_livestatus" in (node.get("sources") or [])
            )
            checkmk_logical_objects = sum(
                1
                for node in logical_objects
                if "checkmk_livestatus" in (node.get("sources") or [])
            )
            verified_fingerprints = sum(
                1
                for node in canonical_hosts
                if str(
                    ((node.get("attributes") or {}).get("identity") or {})
                    .get("fingerprint", {})
                    .get("status", "")
                )
                == "verified"
            )
            fact_hosts = sum(
                1
                for node in canonical_hosts
                if bool((node.get("attributes") or {}).get("facts"))
            )
            record["steps"]["normalization"]["coverage"] = {
                "canonical_hosts": len(canonical_hosts),
                "logical_objects": len(logical_objects),
                "checkmk_machine_hosts": checkmk_machine_hosts,
                "checkmk_logical_objects": checkmk_logical_objects,
                "hosts_with_facts": fact_hosts,
                "hosts_with_verified_fingerprint": verified_fingerprints,
                "hosts_by_monitoring_status": _host_dimension_counts(
                    canonical_hosts, "monitoring"
                ),
                "hosts_by_identity_status": _host_dimension_counts(
                    canonical_hosts, "identity"
                ),
                "hosts_by_access_status": _host_dimension_counts(
                    canonical_hosts, "access"
                ),
                "hosts_by_inventory_status": _host_dimension_counts(
                    canonical_hosts, "inventory"
                ),
                "hosts_without_facts": sorted(
                    str(node.get("name") or node.get("id"))
                    for node in canonical_hosts
                    if not bool((node.get("attributes") or {}).get("facts"))
                ),
                "unresolved_observations": dict(
                    (graph.get("normalization") or {}).get(
                        "unresolved_observations", {}
                    )
                ),
            }
            inventory_content = render_inventory(
                graph,
                baseline,
                disabled,
                juniper_netconf_enabled=self.settings.juniper_netconf_enabled,
                juniper_netconf_user=self.settings.juniper_netconf_user,
                juniper_netconf_port=self.settings.juniper_netconf_port,
                juniper_netconf_private_key_file=(
                    self.settings.juniper_netconf_private_key_file
                ),
            )
            await asyncio.to_thread(
                write_validated_inventory,
                inventory_content,
                output_path=self.settings.runtime_inventory_path,
                lock_path=self.settings.inventory_lock_path,
                ansible_inventory_binary=self.settings.ansible_inventory_binary,
            )
            record["steps"]["inventory"] = {
                "state": "completed",
                "phase": "final",
                "path": self.settings.runtime_inventory_path,
                "generation": graph["generation"],
            }
            await self._checkpoint(selected_run_id, record)
            record["steps"]["publish"] = {"state": "running"}
            await self._checkpoint(selected_run_id, record)
            logger.info("DISCOVERY_STEP_START run_id=%s step=publish", selected_run_id)
            generation = await self.repository.publish(graph)
            record["generation"] = generation
            record["summary"] = graph.get("summary", {})
            record["steps"]["publish"] = {
                "state": "completed",
                "generation": generation,
            }
            partial_steps = sorted(
                name
                for name, step in record["steps"].items()
                if isinstance(step, Mapping) and step.get("state") == "partial"
            )
            record["partial_steps"] = partial_steps
            record["state"] = (
                "partial" if record["errors"] or partial_steps else "completed"
            )
            await self._checkpoint(selected_run_id, record)
            logger.info(
                "DISCOVERY_RUN_COMPLETED run_id=%s state=%s generation=%s",
                selected_run_id,
                record["state"],
                generation,
            )
            return record
        except Exception as exc:
            record["errors"].append(_error("pipeline", exc))
            record["state"] = "failed"
            await self._checkpoint(selected_run_id, record)
            logger.exception("DISCOVERY_RUN_FAILED run_id=%s", selected_run_id)
            return record
        finally:
            heartbeat_stop.set()
            await heartbeat_task
            record["finished_at"] = _utc_now()
            await self._checkpoint(selected_run_id, record)
            await self.release_run_lock(selected_run_id)

    # Build the operator-facing inventory from the collected topology evidence.
    # It validates the proposed inventory before writing the requested output.
    async def inventory_build(self, *, force: bool = False) -> dict[str, Any]:
        graph = await self.repository.get_graph()
        if force or not graph:
            run = await self.run(mode="quick", force=force)
            if run.get("state") not in {"completed", "partial"}:
                raise RuntimeError("quick discovery failed; inventory was not updated")
            graph = await self.repository.get_graph()
        if not graph:
            raise RuntimeError("no published topology is available")
        baseline, disabled = parse_inventory_baseline(
            self.settings.ansible_inventory_baseline
        )
        content = render_inventory(
            graph,
            baseline,
            disabled,
            juniper_netconf_enabled=self.settings.juniper_netconf_enabled,
            juniper_netconf_user=self.settings.juniper_netconf_user,
            juniper_netconf_port=self.settings.juniper_netconf_port,
            juniper_netconf_private_key_file=(
                self.settings.juniper_netconf_private_key_file
            ),
        )
        target = await asyncio.to_thread(
            write_validated_inventory,
            content,
            output_path=self.settings.runtime_inventory_path,
            lock_path=self.settings.inventory_lock_path,
            ansible_inventory_binary=self.settings.ansible_inventory_binary,
        )
        return {
            "state": "completed",
            "path": str(target),
            "generation": graph.get("generation"),
            "summary": graph.get("summary", {}),
        }


# Collect allow-listed host facts through the inventory SSH path.
# Results become discovery observations; errors are retained for coverage reporting.
def _collect_ansible_facts(
    inventory_path: str,
    timeout_seconds: int,
    forks: int,
    ansible_config_path: str | None = None,
    ansible_vault_vars_path: str | None = None,
    ansible_vault_password_file: str | None = None,
    ansible_ssh_password_mechanism: str = "ssh_askpass",
    ansible_ssh_common_args: str = "",
    juniper_netconf_ssh_binary: str = "ssh",
    juniper_netconf_ssh_common_args: str = ("-o PubkeyAcceptedAlgorithms=+ssh-rsa"),
    juniper_netconf_timeout_seconds: float = 30.0,
    juniper_netconf_discovery_concurrency: int = 4,
    ansible_gather_subset: list[str] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    try:
        import ansible_runner  # type: ignore
    except ImportError as exc:
        raise RuntimeError("ansible-runner is not installed") from exc
    gather_subset = ansible_gather_subset or ["all", "!facter", "!ohai"]
    facts: dict[str, dict[str, Any]] = {}
    failures: list[dict[str, Any]] = []
    linux_candidates = inventory_ssh_targets(
        inventory_path,
        {"linux", "freebsd"},
    )
    pfsense_names = {
        target.name
        for target in inventory_ssh_targets(inventory_path, {"pfsense"})
    }
    linux_target_names = {
        target.name for target in linux_candidates if target.name not in pfsense_names
    }

    # Check event handler for discovery observations.
    def event_handler(event: dict[str, Any]) -> bool:
        data = event.get("event_data", {})
        host = data.get("host")
        result = data.get("res", {})
        event_name = event.get("event")
        if event_name == "runner_on_ok" and host and isinstance(result, dict):
            value = result.get("ansible_facts")
            if isinstance(value, dict):
                facts[str(host)] = value
        elif event_name in {"runner_on_failed", "runner_on_unreachable"} and host:
            failures.append(
                {
                    "host": str(host),
                    "event": event_name,
                    "message": str(result.get("msg") or "")[:500],
                }
            )
        return True

    configured_files = {
        "ansible_config_path": ansible_config_path,
        "ansible_vault_vars_path": ansible_vault_vars_path,
        "ansible_vault_password_file": ansible_vault_password_file,
    }
    for name, value in configured_files.items():
        if value and not Path(value).is_file():
            raise RuntimeError(f"configured {name} does not exist: {value}")

    with tempfile.TemporaryDirectory(prefix="nerdush-runner-") as private_data_dir:
        project_dir = Path(private_data_dir) / "project"
        project_dir.mkdir(mode=0o700)
        playbook_name = "nerdush_facts.yml"
        playbook: list[dict[str, Any]] = [
            {
                "name": "Collect Nerdush topology facts",
                # Permission and access method are separate axes: the playbook
                # targets their intersection so an operating system label can
                # never grant the right to connect.
                "hosts": "linux:freebsd:&managed:!pfsense",
                "gather_facts": False,
                "check_mode": True,
                "tasks": [
                    {
                        "name": "Gather bounded host facts",
                        "ansible.builtin.setup": {"gather_subset": gather_subset},
                    }
                ],
            },
        ]
        if ansible_vault_vars_path:
            playbook[0]["vars_files"] = [ansible_vault_vars_path]
        (project_dir / playbook_name).write_text(
            json.dumps(playbook, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        envvars = {
            "ANSIBLE_NOCOLOR": "1",
            "ANSIBLE_SSH_PASSWORD_MECHANISM": ansible_ssh_password_mechanism,
        }
        if ansible_config_path:
            envvars["ANSIBLE_CONFIG"] = ansible_config_path
        if ansible_vault_password_file:
            envvars["ANSIBLE_VAULT_PASSWORD_FILE"] = ansible_vault_password_file
        cmdline_parts = ["--check", "--forks", str(int(forks))]
        if ansible_ssh_common_args.strip():
            cmdline_parts.extend(
                ["--ssh-common-args", shlex.quote(ansible_ssh_common_args)]
            )
        result = ansible_runner.run(
            private_data_dir=private_data_dir,
            project_dir=str(project_dir),
            inventory=inventory_path,
            playbook=playbook_name,
            cmdline=" ".join(cmdline_parts),
            quiet=True,
            json_mode=True,
            suppress_ansible_output=True,
            event_handler=event_handler,
            envvars=envvars,
            timeout=int(timeout_seconds),
        )
    linux_fact_names = set(facts)
    linux_hosts_ok = len(linux_fact_names)
    linux_hosts_missing = sorted(linux_target_names - linux_fact_names)
    if linux_hosts_missing:
        failures.append(
            {
                "component": "ansible-runner",
                "event": "facts_missing",
                "count": len(linux_hosts_missing),
                "hosts": linux_hosts_missing,
                "message": (
                    "The generated inventory selected Linux/FreeBSD targets, "
                    "but setup facts were not returned for all of them."
                ),
            }
        )
    junos_facts, junos_failures = collect_inventory_juniper_facts(
        inventory_path,
        ssh_binary=juniper_netconf_ssh_binary,
        ssh_common_args=juniper_netconf_ssh_common_args,
        timeout_seconds=juniper_netconf_timeout_seconds,
        forks=juniper_netconf_discovery_concurrency,
    )
    facts.update(junos_facts)
    failures.extend(junos_failures)
    state = "completed" if result.status == "successful" and not failures else "partial"
    return facts, {
        "state": state,
        "backend": "hybrid",
        "linux_backend": "ansible-runner",
        "check_mode": True,
        "fixed_modules": [
            "ansible.builtin.setup",
        ],
        "fixed_collectors": [
            "ansible.builtin.setup",
            "openssh-netconf:get-system-information",
            "openssh-netconf:get-chassis-inventory",
            "openssh-netconf:get-interface-information:terse",
            "openssh-netconf:get-lldp-neighbors-information",
            "openssh-netconf:get-system-uptime-information",
        ],
        "ansible_configured": bool(ansible_config_path),
        "ssh_password_mechanism": ansible_ssh_password_mechanism,
        "ssh_common_args": ansible_ssh_common_args,
        "vault_password_fallback": bool(
            ansible_vault_vars_path and ansible_vault_password_file
        ),
        "hosts_ok": len(facts),
        "linux_hosts_targeted": len(linux_target_names),
        "linux_hosts_ok": linux_hosts_ok,
        "linux_hosts_missing": linux_hosts_missing,
        "junos_backend": "openssh-netconf",
        "junos_hosts_targeted": len(junos_facts) + len(junos_failures),
        "junos_hosts_ok": len(junos_facts),
        "junos_failures": len(junos_failures),
        "failures": failures,
        "runner_status": result.status,
        "runner_rc": result.rc,
    }


def _services_by_host(
    checkmk: Mapping[str, Any] | None,
) -> dict[str, list[dict[str, Any]]]:
    """Group the Check_MK service catalogue by the host that owns each service."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for service in (checkmk or {}).get("services", []) or []:
        if not isinstance(service, Mapping):
            continue
        host = str(service.get("host_name") or "").strip()
        if host:
            grouped.setdefault(host, []).append(dict(service))
    return grouped


def _host_dimension_counts(
    nodes: list[Mapping[str, Any]], dimension: str
) -> dict[str, int]:
    """Count one explicit host-status dimension without conflating its axes."""

    counts: dict[str, int] = {}
    for node in nodes:
        attributes = node.get("attributes") or {}
        branch = attributes.get(dimension) if isinstance(attributes, Mapping) else {}
        status = (
            str(branch.get("status") or "unknown")
            if isinstance(branch, Mapping)
            else "unknown"
        )
        counts[status] = counts.get(status, 0) + 1
    return dict(sorted(counts.items()))


# Produce utc now for discovery observations.
def _utc_now() -> str:
    import datetime as dt

    return dt.datetime.now(dt.timezone.utc).isoformat()


# Produce error for discovery observations.
def _error(step: str, exc: Exception) -> dict[str, str]:
    return {
        "step": step,
        "type": type(exc).__name__,
        "message": str(exc)[:2000],
    }
