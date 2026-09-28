import asyncio
import json
import threading
import time
from unittest.mock import patch

import pytest
from nerdush.config import TopologySettings
from nerdush.discovery.linux_openssh import SSHCommandResult
from nerdush.discovery.linux_proc_tools import (
    LinuxProcService,
    LinuxTarget,
    build_linux_probe,
    execute_linux_probe,
    inventory_linux_targets,
    normalise_probe_data,
    parse_probe_output,
)


class FakeRedis:
    # Initialize FakeRedis from the supplied settings and collaborators.
    def __init__(self):
        self.values = {}

    # Retrieve the requested value.
    def _get(self, key):
        item = self.values.get(key)
        if item is None:
            return None
        value, expires = item
        if expires is not None and expires <= time.monotonic():
            self.values.pop(key, None)
            return None
        return value

    # Retrieve the requested value.
    async def get(self, key):
        return self._get(key)

    # Set the requested value.
    async def set(self, key, value, *, nx=False, ex=None, px=None):
        if nx and self._get(key) is not None:
            return False
        ttl = float(ex) if ex is not None else (float(px) / 1000 if px else None)
        expires = time.monotonic() + ttl if ttl is not None else None
        self.values[key] = (value, expires)
        return True

    # Set up the test scenario for pttl.
    async def pttl(self, key):
        item = self.values.get(key)
        if item is None or self._get(key) is None:
            return -2
        expires = item[1]
        if expires is None:
            return -1
        return max(0, int((expires - time.monotonic()) * 1000))

    # Set up the test scenario for eval.
    async def eval(self, _script, _count, key, token):
        if self._get(key) == token:
            self.values.pop(key, None)
            return 1
        return 0


# Regression case: linux probes are fixed read only and validate selectors.
def test_linux_probes_are_fixed_read_only_and_validate_selectors():
    system = build_linux_probe("system")
    assert "/proc/uptime" in system.command
    assert "/proc/sys/kernel/hostname" in system.command
    assert "/proc/cmdline" not in system.command
    assert "/proc/sys/kernel/hostname" in system.command
    assert "> /" not in system.command

    network = build_linux_probe("network", selector="enp1s0.100")
    assert "/sys/class/net/enp1s0.100" in network.command
    storage = build_linux_probe("storage", selector="nvme0n1")
    assert "/sys/block/nvme0n1" in storage.command

    with pytest.raises(ValueError):
        build_linux_probe("network", selector="eth0;reboot")
    with pytest.raises(ValueError):
        build_linux_probe("storage", selector="../../sda")
    with pytest.raises(ValueError):
        build_linux_probe("system", selector="/proc/1/environ")
    with pytest.raises(ValueError):
        build_linux_probe("shell")

    logs = build_linux_probe(
        "log_anomalies",
        selector=json.dumps(
            {
                "since_minutes": 360,
                "query": "sshd; reboot",
                "regex": r"ceph.*(?:slow ops|osd.*down); touch /tmp/pwned",
                "max_events": 50,
            }
        ),
    )
    assert "journalctl" in logs.command
    assert "/var/log/syslog" in logs.command
    assert "fallback_dmesg" in logs.command
    assert "sshd; reboot" not in logs.command
    assert "touch /tmp/pwned" not in logs.command


# Regression case: log anomalies are deduplicated classified and locally filtered.
def test_log_anomalies_are_deduplicated_classified_and_locally_filtered():
    selector = json.dumps({"since_minutes": 60, "query": "storage", "max_events": 10})
    data = normalise_probe_data(
        "log_anomalies",
        {
            "command:journal_priority": (
                "2026-08-28T01:00:00+0000 node kernel: I/O error on sda\n"
                "2026-08-28T00:59:00+0000 node systemd: Unit backup failed"
            ),
            "command:journal_kernel": (
                "2026-08-28T01:00:00+0000 node kernel: I/O error on sda\n"
                "2026-08-28T00:58:00+0000 node kernel: Attached SCSI disk"
            ),
        },
        selector=selector,
    )

    assert data["source_mode"] == "journalctl"
    assert data["matched_events"] == 1
    assert data["counts"]["severity"] == {"critical": 1}
    assert data["events"][0]["category"] == "storage"
    assert data["events"][0]["signal"] == "storage_io_failure"


# Regression case: llm regex adds local matches without replacing baseline classifier.
def test_llm_regex_adds_local_matches_without_replacing_baseline_classifier():
    selector = json.dumps(
        {
            "since_minutes": 60,
            "query": "",
            "regex": r"ceph.*(?:slow ops|osd.*down|mon.*quorum|bluefs.*error)",
            "max_events": 10,
        }
    )
    data = normalise_probe_data(
        "log_anomalies",
        {
            "command:journal_all": (
                "2026-08-28T01:00:00+0000 node ceph: 12 slow ops, "
                "oldest one blocked for 45 sec\n"
                "2026-08-28T00:59:00+0000 node kernel: OOM-kill process 123"
            )
        },
        selector=selector,
    )

    assert data["regex_used"].startswith("ceph")
    assert data["regex_matched_lines"] == 1
    assert data["regex_error"] is None
    assert {item["signal"] for item in data["events"]} == {
        "llm_regex_match",
        "out_of_memory",
    }


# Regression case: invalid llm regex does not disable baseline detection.
def test_invalid_llm_regex_does_not_disable_baseline_detection():
    selector = json.dumps(
        {
            "since_minutes": 60,
            "query": "",
            "regex": "([unterminated",
            "max_events": 10,
        }
    )
    data = normalise_probe_data(
        "log_anomalies",
        {"command:journal_kernel": "kernel: Out of memory: Killed process 42"},
        selector=selector,
    )

    assert data["regex_error"].startswith("invalid_regex:")
    assert data["events"][0]["signal"] == "out_of_memory"


# Regression case: pathological llm regex is stopped by runtime limit.
def test_pathological_llm_regex_is_stopped_by_runtime_limit():
    selector = json.dumps(
        {
            "since_minutes": 60,
            "query": "",
            "regex": "(a+)+$",
            "max_events": 10,
        }
    )
    data = normalise_probe_data(
        "log_anomalies",
        {"command:journal_all": "service: " + ("a" * 10_000) + "!"},
        selector=selector,
    )

    assert data["regex_error"] in {"regex_line_timeout", "regex_total_timeout"}


# Regression case: inventory targets are restricted to linux group.
def test_inventory_targets_are_restricted_to_linux_group(tmp_path):
    inventory = tmp_path / "hosts"
    inventory.write_text(
        """
[linux]
node1 ansible_host=192.0.2.10 ansible_user=root
node2 ansible_host=192.0.2.11

[juniper_netconf]
qfx01 ansible_host=192.0.2.20
""".strip(),
        encoding="utf-8",
    )

    assert inventory_linux_targets(inventory) == [
        LinuxTarget("node1", "192.0.2.10", user="root"),
        LinuxTarget("node2", "192.0.2.11"),
    ]


# Regression case: probe output is parsed and normalised.
def test_probe_output_is_parsed_and_normalised():
    files = parse_probe_output(
        """
@@NERDUSH_FILE:/proc/uptime@@
123.5 10.0
@@NERDUSH_FILE:/proc/loadavg@@
0.10 0.20 0.30 1/100 42
@@NERDUSH_FILE:/proc/sys/kernel/hostname@@
node1
@@NERDUSH_FILE:/proc/sys/kernel/osrelease@@
6.8.0
@@NERDUSH_FILE:/proc/version@@
Linux version 6.8.0
@@NERDUSH_FILE:/proc/sys/kernel/random/boot_id@@
boot-id
@@NERDUSH_FILE:/proc/1/cgroup@@
0::/system.slice
""".strip()
    )
    result = normalise_probe_data("system", files)
    assert result["hostname"] == "node1"
    assert result["uptime_seconds"] == 123.5
    assert result["load_average"] == {"1m": 0.1, "5m": 0.2, "15m": 0.3}


# Regression case: hardware probe collects and normalises gpu inventory.
def test_hardware_probe_collects_and_normalises_gpu_inventory() -> None:
    probe = build_linux_probe("hardware")
    assert "nvidia-smi" in probe.command
    assert "lspci" in probe.command
    data = normalise_probe_data(
        "hardware",
        {"command:nvidia_gpus": ("0, NVIDIA A100, GPU-123, 40960, 1024, 61, 54")},
    )

    assert data["gpu_count"] == 1
    assert data["gpus"][0]["name"] == "NVIDIA A100"
    assert data["gpus"][0]["utilization_percent"] == 61


# Regression case: transport uses direct openssh with fixed probe.
def test_transport_uses_direct_openssh_with_fixed_probe():
    with patch(
        "nerdush.discovery.linux_proc_tools.execute_ssh_command",
        return_value=SSHCommandResult(0, "@@NERDUSH_FILE:/proc/uptime@@\n1 2\n", ""),
    ) as execute:
        output = execute_linux_probe(
            LinuxTarget("node1", "192.0.2.10", user="root"),
            build_linux_probe("system"),
            settings=TopologySettings(),
        )
    assert output.startswith("@@NERDUSH_FILE:/proc/uptime@@")
    command = execute.call_args.args[1]
    assert command.startswith("LC_ALL=C")
    assert "sudo" not in command
    assert "ansible" not in command


# Regression case: redis cache and cooldown prevent repeated linux queries.
def test_redis_cache_and_cooldown_prevent_repeated_linux_queries():
    # Run the requested value.
    async def run():
        settings = TopologySettings(linux_proc_tool_min_interval_seconds=10)
        service = LinuxProcService(FakeRedis(), settings)
        target = LinuxTarget("node1", "192.0.2.10")
        output = (
            "@@NERDUSH_FILE:/proc/uptime@@\n123.5 10.0\n"
            "@@NERDUSH_FILE:/proc/loadavg@@\n0.1 0.2 0.3 1/100 42\n"
        )
        with (
            patch(
                "nerdush.discovery.linux_proc_tools.resolve_linux_target",
                return_value=target,
            ),
            patch(
                "nerdush.discovery.linux_proc_tools.execute_linux_probe",
                return_value=output,
            ) as execute,
        ):
            first = await service.query("node1", "system")
            second = await service.query("node1", "system")
            forced = await service.query("node1", "system", force_refresh=True)

        assert first["cache_hit"] is False
        assert second["cache_hit"] is True
        assert forced["error"] == "linux_rate_limited"
        assert execute.call_count == 1

    asyncio.run(run())


# Regression case: singleflight coalesces concurrent identical linux queries.
def test_singleflight_coalesces_concurrent_identical_linux_queries():
    # Run the requested value.
    async def run():
        settings = TopologySettings(
            linux_proc_tool_singleflight_wait_seconds=2,
            linux_proc_tool_min_interval_seconds=0.5,
        )
        service = LinuxProcService(FakeRedis(), settings)
        target = LinuxTarget("node1", "192.0.2.10")
        started = threading.Event()
        release = threading.Event()

        # Execute the requested value.
        def execute(*_args, **_kwargs):
            started.set()
            assert release.wait(1)
            return "@@NERDUSH_FILE:/proc/uptime@@\n123.5 10.0\n"

        with (
            patch(
                "nerdush.discovery.linux_proc_tools.resolve_linux_target",
                return_value=target,
            ),
            patch(
                "nerdush.discovery.linux_proc_tools.execute_linux_probe",
                side_effect=execute,
            ) as execute_mock,
        ):
            first_task = asyncio.create_task(service.query("node1", "system"))
            assert await asyncio.to_thread(started.wait, 1)
            second_task = asyncio.create_task(service.query("node1", "system"))
            await asyncio.sleep(0.05)
            release.set()
            first, second = await asyncio.gather(first_task, second_task)

        assert first["cache_hit"] is False
        assert second["cache_hit"] is True
        assert execute_mock.call_count == 1

    asyncio.run(run())


# Regression case: different linux operations wait for the same host and run once each.
def test_different_linux_operations_wait_for_the_same_host_and_run_once_each():
    # Run the requested value.
    async def run():
        settings = TopologySettings(
            linux_proc_tool_host_lock_wait_seconds=1,
            linux_proc_tool_min_interval_seconds=10,
        )
        service = LinuxProcService(FakeRedis(), settings)
        target = LinuxTarget("node1", "192.0.2.10")
        started = threading.Event()
        release = threading.Event()

        # Execute the requested value.
        def execute(*_args, **_kwargs):
            if not started.is_set():
                started.set()
                assert release.wait(1)
            return "@@NERDUSH_FILE:/proc/uptime@@\n123.5 10.0\n"

        with (
            patch(
                "nerdush.discovery.linux_proc_tools.resolve_linux_target",
                return_value=target,
            ),
            patch(
                "nerdush.discovery.linux_proc_tools.execute_linux_probe",
                side_effect=execute,
            ) as execute_mock,
        ):
            first_task = asyncio.create_task(service.query("node1", "system"))
            assert await asyncio.to_thread(started.wait, 1)
            second_task = asyncio.create_task(service.query("node1", "network_stack"))
            await asyncio.sleep(0.05)
            release.set()
            first, second = await asyncio.gather(first_task, second_task)

        assert "error" not in first
        assert second["error"] == "linux_rate_limited"
        assert execute_mock.call_count == 1

    asyncio.run(run())



# Regression case: concurrent different probes share one ssh session.
def test_concurrent_different_probes_share_one_ssh_session():
    # Run the requested value.
    async def run():
        settings = TopologySettings(linux_proc_tool_batch_window_seconds=0.05)
        service = LinuxProcService(FakeRedis(), settings)
        target = LinuxTarget("node1", "192.0.2.10")
        output = (
            "@@NERDUSH_BUNDLE:0@@\n"
            "@@NERDUSH_FILE:/proc/uptime@@\n123.5 10.0\n"
            "@@NERDUSH_BUNDLE:1@@\n"
            "@@NERDUSH_FILE:/proc/meminfo@@\nMemTotal: 2048 kB\n"
        )
        with (
            patch("nerdush.discovery.linux_proc_tools.resolve_linux_target", return_value=target),
            patch("nerdush.discovery.linux_proc_tools.execute_ssh_command",
                  return_value=SSHCommandResult(0, output, "")) as execute,
        ):
            system, memory = await asyncio.gather(
                service.query("node1", "system"),
                service.query("node1", "memory"),
            )
            assert execute.call_count == 1
            command = execute.call_args.args[1]
            assert "/proc/uptime" in command and "/proc/meminfo" in command
            assert system["operation"] == "system"
            assert memory["operation"] == "memory"
            cached = await service.query("node1", "memory")
            assert cached["cache_hit"] is True

    asyncio.run(run())


# Regression case: zfs probe uses fixed commands and validates structured selector.
def test_zfs_probe_uses_fixed_commands_and_validates_structured_selector():
    summary = build_linux_probe("zfs")
    assert "zfs version" in summary.command
    assert "zpool list" in summary.command
    assert "zfs get all" not in summary.command
    assert "keylocation" not in summary.command

    datasets = build_linux_probe(
        "zfs",
        selector=json.dumps({"view": "datasets", "pool": "dpool16", "offset": 10, "limit": 20}),
    )
    assert "zfs list" in datasets.command
    assert "dpool16" in datasets.command
    assert "NR > 10" in datasets.command

    with pytest.raises(ValueError):
        build_linux_probe("zfs", selector=json.dumps({"view": "shell"}))
    with pytest.raises(ValueError):
        build_linux_probe("zfs", selector=json.dumps({"pool": "dpool16; reboot"}))


# Regression case: zfs output is normalised without exposing key locations.
def test_zfs_output_is_normalised_without_exposing_key_locations():
    summary = normalise_probe_data(
        "zfs",
        {
            "command:zfs_version": "zfs-2.1.11-1\nzfs-kmod-2.1.11-1",
            "command:zpool_version": "zfs-2.1.11-1\nzfs-kmod-2.1.11-1",
            "command:pools": "dpool16\t928867423232\t608795254784\t320072168448\t65%\tONLINE\t12%\t1.00x",
            "command:pool_status": "  pool: dpool16\n state: ONLINE\n  scan: scrub repaired 0B in 08:12:05 with 0 errors",
        },
    )
    assert summary["installed"] is True
    assert summary["pools"][0]["name"] == "dpool16"
    assert summary["pools"][0]["free_bytes"] == 320072168448
    assert "scrub repaired" in "\n".join(summary["pool_status"])

    datasets = normalise_probe_data(
        "zfs",
        {
            "command:datasets": (
                "dpool16\tfilesystem\t608795254784\t320072168448\t1024\t700000000000\t100\t/dpool16\n"
                "dpool16/vm\tfilesystem\t400\t320072168448\t200\t500\t50\t/dpool16/vm"
            )
        },
        selector=json.dumps({"view": "datasets", "pool": "dpool16", "limit": 100}),
    )
    assert datasets["returned_records"] == 2
    assert datasets["datasets"][0]["logical_used_bytes"] == 700000000000

    properties = normalise_probe_data(
        "zfs",
        {
            "command:properties": (
                "dpool16/vm\tcompression\tzstd\tlocal\n"
                "dpool16/vm\tencryption\taes-256-gcm\tlocal\n"
                "dpool16/vm\tkeystatus\tavailable\t-"
            )
        },
        selector=json.dumps({"view": "properties", "pool": "dpool16", "limit": 50}),
    )
    assert properties["datasets"]["dpool16/vm"]["compression"] == {
        "value": "zstd",
        "source": "local",
    }
    assert "keylocation" not in properties["property_names"]

    pool_properties = normalise_probe_data(
        "zfs",
        {
            "command:pool_properties": (
                "dpool16\tautoexpand\toff\tlocal\n"
                "dpool16\tashift\t12\tlocal"
            )
        },
        selector=json.dumps({"view": "pool_properties", "pool": "dpool16", "limit": 50}),
    )
    assert pool_properties["pools"]["dpool16"]["autoexpand"] == {
        "value": "off",
        "source": "local",
    }
    assert "ashift" in pool_properties["property_names"]
