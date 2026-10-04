import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from nerdush.discovery.inventory import (
    is_linux_host,
    render_inventory,
    write_validated_inventory,
)
from nerdush.discovery.probes import (
    _probe_checkmk_agent,
    parse_checkmk_agent_output,
    probe_targets_from_graph,
)
from nerdush.discovery.service import _collect_ansible_facts
from nerdush.topology.hardware import (
    build_hardware_documents,
    matched_hardware_collectors,
    select_hardware_section,
)


# Regression case: full hardware facts are retained and secret fields are redacted.
def test_full_hardware_facts_are_retained_and_secret_fields_are_redacted():
    graph = {
        "generation": "gen-1",
        "nodes": [
            {
                "id": "host:node1",
                "type": "host",
                "name": "node1",
                "aliases": ["node1.example.test", "192.0.2.10"],
                "attributes": {"address": "192.0.2.10"},
            }
        ],
    }
    facts = {
        "node1": {
            "ansible_product_name": "PowerEdge R740",
            "ansible_product_serial": "SERIAL-1",
            "ansible_processor_vcpus": 64,
            "ansible_memtotal_mb": 262144,
            "ansible_devices": {
                "sda": {"model": "SSD", "serial": "DISK-1", "size": "1 TB"}
            },
            "ansible_device_links": {"ids": {"sda": ["wwn-DISK-1"]}},
            "ansible_env": {
                "PATH": "/usr/bin",
                "API_TOKEN": "must-not-survive",
            },
        }
    }

    documents = build_hardware_documents(
        graph, facts, observed_at="2026-08-28T00:00:00+00:00"
    )
    document = documents["host:node1"]

    assert document["facts"]["ansible_devices"] == facts["node1"]["ansible_devices"]
    assert (
        document["facts"]["ansible_device_links"]
        == facts["node1"]["ansible_device_links"]
    )
    assert document["facts"]["ansible_env"]["PATH"] == "/usr/bin"
    assert document["facts"]["ansible_env"]["API_TOKEN"] == "<redacted>"
    assert document["summary"]["storage_devices"] == 1
    assert document["summary"]["product_name"] == "PowerEdge R740"
    storage = select_hardware_section(document, "storage")
    assert storage["facts"]["ansible_devices"]["sda"]["serial"] == "DISK-1"


# Regression case: duplicate hardware collectors are not reported as unmapped.
def test_duplicate_hardware_collectors_are_not_reported_as_unmapped():
    graph = {
        "generation": "gen-duplicate",
        "nodes": [
            {
                "id": "host:intkvm1",
                "type": "host",
                "name": "intkvm1",
                "aliases": [
                    "intkvm1.evogene.secure",
                    "192.168.75.213",
                ],
                "attributes": {
                    "address": "192.168.55.243",
                    "ansible_inventory_name": "intkvm1.evogene.secure",
                },
            }
        ],
    }
    facts = {
        "intkvm1.evogene.secure": {
            "ansible_product_name": "FQDN collector",
        },
        "192.168.75.213": {
            "ansible_product_name": "IP collector",
        },
        "intkvm1": {
            "ansible_product_name": "Canonical collector",
        },
        "unrelated": {
            "ansible_default_ipv4": {"address": "198.51.100.99"},
        },
    }

    documents = build_hardware_documents(
        graph,
        facts,
        observed_at="2026-09-05T00:00:00+00:00",
    )
    document = documents["host:intkvm1"]
    matched = matched_hardware_collectors(documents)

    assert document["collector_host"] == "intkvm1"
    assert document["collector_hosts"] == [
        "192.168.75.213",
        "intkvm1",
        "intkvm1.evogene.secure",
    ]
    assert document["summary"]["product_name"] == "Canonical collector"
    assert matched == {
        "192.168.75.213",
        "intkvm1",
        "intkvm1.evogene.secure",
    }
    assert set(facts) - matched == {"unrelated"}


# Set up the test scenario for checkmk.
def _checkmk():
    return {
        "hosts": [
            {
                "name": "node3",
                "display_name": "ceph-node3",
                "address": "192.0.2.3",
                "parents": ["switch1"],
                "groups": ["linux"],
                "labels": {"criticality": "production"},
                "state": 0,
                "hard_state": 0,
            }
        ],
        "services": [
            {
                "host_name": "node3",
                "description": "Filesystem /",
                "state": 0,
                "hard_state": 0,
                "groups": [],
                "labels": {},
                "check_command": "check_mk",
            }
        ],
    }


# Regression case: inventory excludes logical hosts without connectable addresses.
def test_inventory_excludes_logical_hosts_without_connectable_addresses():
    graph = {
        "generation": "test",
        "nodes": [
            {
                "type": "host",
                "name": "operations-backup",
                "sources": ["checkmk_livestatus"],
                "attributes": {
                    "address": "0.0.0.0",
                    "criticality": "production",
                },
            },
            {
                "type": "host",
                "name": "node3",
                "sources": ["checkmk_livestatus"],
                "attributes": {
                    "address": "192.0.2.3",
                    "criticality": "production",
                    "checkmk_groups": ["linux"],
                },
            },
        ],
    }
    content = render_inventory(
        graph,
        {
            "operations-backup": {"ansible_host": "0.0.0.0"},
            "node3": {"ansible_host": "192.0.2.3"},
        },
        set(),
    )
    assert "operations-backup" not in content
    assert "node3 ansible_host=192.0.2.3" in content


# Regression case: inventory includes host explicitly permitted by the baseline.
def test_inventory_includes_host_explicitly_permitted_by_the_baseline():
    graph = {
        "generation": "test",
        "nodes": [
            {
                "type": "host",
                "name": "winitu",
                "sources": ["ansible_inventory"],
                "attributes": {
                    "address": "192.0.2.166",
                    "criticality": "unmonitored",
                },
            },
            {
                "type": "host",
                "name": "node3",
                "sources": ["checkmk_livestatus"],
                "attributes": {
                    "address": "192.0.2.3",
                    "criticality": "production",
                    "checkmk_groups": ["linux"],
                },
            },
        ],
    }
    content = render_inventory(
        graph,
        {
            "winitu": {
                "ansible_host": "192.0.2.166",
                "ansible_python_interpreter": "/opt/python3.9/bin/python3.9",
            },
            "node3": {"ansible_host": "192.0.2.3"},
        },
        set(),
    )
    assert "winitu ansible_host=192.0.2.166" in content
    assert "node3 ansible_host=192.0.2.3" in content


# Regression case: inventory contains only explicit linux hosts.
def test_inventory_contains_only_explicit_linux_hosts():
    graph = {
        "generation": "test",
        "nodes": [
            {
                "type": "host",
                "name": "linux-node",
                "sources": ["checkmk_livestatus"],
                "attributes": {
                    "address": "192.0.2.10",
                    "checkmk_labels": {"cmk/os_type": "linux"},
                },
            },
            {
                "type": "host",
                "name": "windows-node",
                "sources": ["checkmk_livestatus"],
                "attributes": {
                    "address": "192.0.2.11",
                    "checkmk_labels": {"cmk/os_type": "windows"},
                },
            },
            {
                "type": "host",
                "name": "junos-node",
                "sources": ["checkmk_livestatus", "nmap"],
                "attributes": {
                    "address": "192.0.2.12",
                    "checkmk_labels": {"cmk/device_type": "switch"},
                    "nmap": {"os": {"name": "Juniper JUNOS"}},
                },
            },
            {
                "type": "host",
                "name": "freebsd-node",
                "sources": ["nmap"],
                "attributes": {
                    "address": "192.0.2.13",
                    "nmap": {"os": {"classes": [{"osfamily": "FreeBSD"}]}},
                },
            },
        ],
    }
    content = render_inventory(graph, {}, set())
    assert "linux-node ansible_host=192.0.2.10" in content
    # Every permitted machine is listed; the access method decides the group,
    # so an unsupported platform is visible instead of silently missing.
    for group in ("[linux]", "[windows]", "[junos]"):
        assert group in content
    # Seen only by the scanner: observation is not permission.
    assert "freebsd-node" not in content


# Regression case: checkmk agent linux evidence allows ansible inventory.
def test_checkmk_agent_linux_evidence_allows_ansible_inventory():
    node = {
        "type": "host",
        "name": "agent-linux",
        "sources": ["checkmk_livestatus", "service_probes"],
        "attributes": {
            "address": "192.0.2.20",
            "probes": {"checkmk_agent": {"available": True, "agent_os": "linux"}},
        },
    }
    assert is_linux_host(node) is True
    content = render_inventory({"generation": "test", "nodes": [node]}, {}, set())
    assert "agent-linux ansible_host=192.0.2.20" in content


# Regression case: juniper with open netconf uses read only key account.
def test_juniper_with_open_netconf_uses_read_only_key_account():
    graph = {
        "generation": "test",
        "nodes": [
            {
                "id": "host:junos-310",
                "type": "host",
                "name": "junos-310",
                "sources": ["checkmk_livestatus", "nmap"],
                "attributes": {
                    "address": "192.0.2.243",
                    "nmap": {"os": {"name": "Juniper JUNOS"}},
                },
            },
            {
                "id": "endpoint:netconf",
                "type": "service",
                "name": "netconf-ssh",
                "attributes": {
                    "service_kind": "network_endpoint",
                    "protocol": "tcp",
                    "port": 830,
                },
            },
        ],
        "edges": [
            {
                "relation": "runs_on",
                "from": "endpoint:netconf",
                "to": "host:junos-310",
            }
        ],
    }
    content = render_inventory(
        graph,
        {},
        set(),
        juniper_netconf_enabled=True,
        juniper_netconf_user="nerdush-netconf",
        juniper_netconf_port=830,
        juniper_netconf_private_key_file="/opt/nerdush/keys/id_rsa",
    )
    assert "[juniper_netconf]" in content
    assert "junos-310 ansible_host=192.0.2.243" in content
    assert "ansible_host=192.0.2.243" in content
    assert "ansible_connection" not in content
    assert "ansible_network_os" not in content
    assert "ansible_port=830" in content
    assert "ansible_private_key_file=/opt/nerdush/keys/id_rsa" in content
    assert "ansible_user=nerdush-netconf" in content


# Regression case: openshift production worker uses core with sudo.
def test_openshift_production_worker_uses_core_with_sudo():
    node = {
        "id": "host:worker3-prod",
        "type": "host",
        "name": "worker3-prod",
        "sources": ["checkmk_livestatus"],
        "attributes": {
            "address": "192.0.2.3",
            "probes": {"checkmk_agent": {"available": True, "agent_os": "linux"}},
        },
    }
    content = render_inventory({"generation": "test", "nodes": [node]}, {}, set())
    assert "worker3-prod" in content
    assert "ansible_user=core" in content
    assert "ansible_become=true" in content
    assert "ansible_become_method=sudo" in content
    assert "ansible_become_user=root" in content


# Regression case: probe targets exclude unverified scans and include permitted baseline.
def test_probe_targets_exclude_unverified_scans_and_include_permitted_baseline():
    graph = {
        "nodes": [
            {
                "type": "host",
                "name": "windows-node",
                "sources": ["checkmk_livestatus"],
                "attributes": {"address": "192.0.2.30"},
            },
            {
                "type": "host",
                "name": "switch",
                "sources": ["nmap"],
                "attributes": {"address": "192.0.2.31"},
            },
            {
                "type": "host",
                "name": "logical",
                "sources": ["checkmk_livestatus"],
                "attributes": {"address": "0.0.0.0"},
            },
            {
                "type": "host",
                "name": "baseline-only",
                "sources": ["ansible_inventory"],
                "attributes": {"address": "192.0.2.32"},
            },
        ]
    }
    assert probe_targets_from_graph(graph) == {
        "windows-node": "192.0.2.30",
        "baseline-only": "192.0.2.32",
    }


# Regression case: checkmk agent parser keeps metadata not raw output.
def test_checkmk_agent_parser_keeps_metadata_not_raw_output():
    parsed = parse_checkmk_agent_output(
        b"<<<check_mk>>>\nVersion: 2.3.0\nAgentOS: linux\n<<<df>>>\n/dev/sda1\n",
        65_536,
    )
    assert parsed["available"] is True
    assert parsed["agent_os"] == "linux"
    assert parsed["sections"] == ["check_mk", "df"]
    assert "output" not in parsed


# Regression case: checkmk agent probe uses native asyncio tcp.
def test_checkmk_agent_probe_uses_native_asyncio_tcp():
    # Set up the test scenario for scenario.
    async def scenario():
        import asyncio

        # Set up the test scenario for handler.
        async def handler(_reader, writer):
            writer.write(b"<<<check_mk>>>\nAgentOS: linux\n<<<df>>>\n")
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            return await _probe_checkmk_agent(
                "127.0.0.1",
                port=port,
                timeout_seconds=1,
                max_bytes=65_536,
            )
        finally:
            server.close()
            await server.wait_closed()

    import asyncio

    result = asyncio.run(scenario())
    assert result["available"] is True
    assert result["agent_os"] == "linux"
    assert result["tcp_response"] is True


# Regression case: inventory write validates then atomically replaces.
def test_inventory_write_validates_then_atomically_replaces(tmp_path: Path):
    target = tmp_path / "opt" / "nerdush" / "ansible-hosts"
    temporary = target.with_name(".ansible-hosts.new")
    completed = type("Completed", (), {"returncode": 0, "stderr": ""})()
    with (
        patch("nerdush.discovery.inventory.RUNTIME_INVENTORY_PATH", target),
        patch("nerdush.discovery.inventory.subprocess.run", return_value=completed),
    ):
        written = write_validated_inventory(
            "[production]\nnode3 ansible_host=192.0.2.3\n",
            output_path=target,
            lock_path=tmp_path / "lock",
        )
    assert written == target
    assert target.read_text(encoding="utf-8").startswith("[production]")
    assert target.stat().st_mode & 0o777 == 0o600
    assert temporary.exists() is False


# Regression case: ansible facts default gather subset is broad.
def test_ansible_facts_default_gather_subset_is_broad(tmp_path: Path) -> None:
    inventory = tmp_path / "ansible-hosts"
    inventory.write_text("[linux]\nnode3 ansible_host=192.0.2.3\n", encoding="utf-8")
    captured = {}

    # Provide a test double for run.
    def fake_run(**kwargs):
        captured["playbook_content"] = json.loads(
            (Path(kwargs["project_dir"]) / kwargs["playbook"]).read_text(
                encoding="utf-8"
            )
        )
        kwargs["event_handler"]({"event": "runner_on_ok", "event_data": {}})
        return SimpleNamespace(status="successful", rc=0)

    fake_module = SimpleNamespace(run=fake_run)
    with (
        patch.dict(sys.modules, {"ansible_runner": fake_module}),
        patch(
            "nerdush.discovery.service.collect_inventory_juniper_facts",
            return_value=({}, []),
        ),
    ):
        # No ansible_gather_subset argument at all -- the function must fall
        # back to the broad default rather than requiring every caller to
        # know the literal.
        _collect_ansible_facts(str(inventory), 60, 10)

    task = captured["playbook_content"][0]["tasks"][0]
    assert task["ansible.builtin.setup"]["gather_subset"] == [
        "all",
        "!facter",
        "!ohai",
    ]


# Regression case: ansible facts gather subset comes from the caller not a literal.
def test_ansible_facts_gather_subset_comes_from_the_caller_not_a_literal(
    tmp_path: Path,
) -> None:
    inventory = tmp_path / "ansible-hosts"
    inventory.write_text("[linux]\nnode3 ansible_host=192.0.2.3\n", encoding="utf-8")
    captured = {}

    # Provide a test double for run.
    def fake_run(**kwargs):
        captured["playbook_content"] = json.loads(
            (Path(kwargs["project_dir"]) / kwargs["playbook"]).read_text(
                encoding="utf-8"
            )
        )
        kwargs["event_handler"]({"event": "runner_on_ok", "event_data": {}})
        return SimpleNamespace(status="successful", rc=0)

    fake_module = SimpleNamespace(run=fake_run)
    with (
        patch.dict(sys.modules, {"ansible_runner": fake_module}),
        patch(
            "nerdush.discovery.service.collect_inventory_juniper_facts",
            return_value=({}, []),
        ),
    ):
        _collect_ansible_facts(
            str(inventory),
            60,
            10,
            ansible_gather_subset=["min", "network"],
        )

    task = captured["playbook_content"][0]["tasks"][0]
    assert task["ansible.builtin.setup"]["gather_subset"] == ["min", "network"]


# Regression case: ansible facts use config and vault password fallback.
def test_ansible_facts_use_config_and_vault_password_fallback(tmp_path: Path):
    inventory = tmp_path / "ansible-hosts"
    inventory.write_text("[linux]\nnode3 ansible_host=192.0.2.3\n", encoding="utf-8")
    ansible_config = tmp_path / "ansible.cfg"
    vault_vars = tmp_path / "secrets.yml"
    vault_password = tmp_path / "vault_pass.txt"
    ansible_config.write_text("[defaults]\nremote_user=root\n", encoding="utf-8")
    vault_vars.write_text("encrypted-placeholder\n", encoding="utf-8")
    vault_password.write_text("password-placeholder\n", encoding="utf-8")
    captured = {}

    # Provide a test double for run.
    def fake_run(**kwargs):
        captured.update(kwargs)
        captured["playbook_content"] = json.loads(
            (Path(kwargs["project_dir"]) / kwargs["playbook"]).read_text(
                encoding="utf-8"
            )
        )
        kwargs["event_handler"](
            {
                "event": "runner_on_ok",
                "event_data": {
                    "host": "node3",
                    "res": {"ansible_facts": {"ansible_hostname": "node3"}},
                },
            }
        )
        return SimpleNamespace(status="successful", rc=0)

    fake_module = SimpleNamespace(run=fake_run)
    with (
        patch.dict(sys.modules, {"ansible_runner": fake_module}),
        patch(
            "nerdush.discovery.service.collect_inventory_juniper_facts",
            return_value=(
                {"junos-310": {"ansible_net_hostname": "junos-310"}},
                [],
            ),
        ) as junos_collect,
    ):
        facts, status = _collect_ansible_facts(
            str(inventory),
            60,
            10,
            str(ansible_config),
            str(vault_vars),
            str(vault_password),
            "ssh_askpass",
            "-o PubkeyAcceptedAlgorithms=+ssh-rsa",
            "ssh",
            "-o PubkeyAcceptedAlgorithms=+ssh-rsa",
            30,
        )

    assert captured["envvars"]["ANSIBLE_CONFIG"] == str(ansible_config)
    assert captured["envvars"]["ANSIBLE_VAULT_PASSWORD_FILE"] == str(vault_password)
    assert captured["envvars"]["ANSIBLE_SSH_PASSWORD_MECHANISM"] == "ssh_askpass"
    assert "--ssh-common-args" in captured["cmdline"]
    assert "PubkeyAcceptedAlgorithms=+ssh-rsa" in captured["cmdline"]
    assert captured["playbook_content"][0]["vars_files"] == [str(vault_vars)]
    assert captured["playbook_content"][0]["hosts"] == "linux:freebsd:&managed:!pfsense"
    assert len(captured["playbook_content"]) == 1
    assert "module" not in captured
    assert captured["playbook"] == "nerdush_facts.yml"
    assert facts["node3"]["ansible_hostname"] == "node3"
    assert facts["junos-310"]["ansible_net_hostname"] == "junos-310"
    assert status["vault_password_fallback"] is True
    assert status["ssh_password_mechanism"] == "ssh_askpass"
    assert status["ssh_common_args"] == "-o PubkeyAcceptedAlgorithms=+ssh-rsa"
    assert status["fixed_modules"] == ["ansible.builtin.setup"]
    assert "openssh-netconf:get-system-information" in status["fixed_collectors"]
    assert status["backend"] == "hybrid"
    assert status["linux_backend"] == "ansible-runner"
    assert status["junos_backend"] == "openssh-netconf"
    assert status["junos_hosts_targeted"] == 1
    assert status["junos_hosts_ok"] == 1
    junos_collect.assert_called_once_with(
        str(inventory),
        ssh_binary="ssh",
        ssh_common_args="-o PubkeyAcceptedAlgorithms=+ssh-rsa",
        timeout_seconds=30,
        forks=4,
    )


class _MemoryRedis:
    # Initialize _MemoryRedis from the supplied settings and collaborators.
    def __init__(self):
        self.values: dict[str, str] = {}
        self.lists: dict[str, list[str]] = {}
        self.expirations: dict[str, int | None] = {}

    # Set the requested value.
    async def set(self, key, value, **kwargs):
        self.values[str(key)] = str(value)
        self.expirations[str(key)] = kwargs.get("ex")
        return True

    # Retrieve the requested value.
    async def get(self, key):
        return self.values.get(str(key))

    # Delete the requested value.
    async def delete(self, *keys):
        removed = 0
        for key in keys:
            selected = str(key)
            if selected in self.values:
                removed += 1
                self.values.pop(selected)
            self.lists.pop(selected, None)
            self.expirations.pop(selected, None)
        return removed

    # Set up the test scenario for lrange.
    async def lrange(self, key, start, end):
        values = self.lists.get(str(key), [])
        return values[start:] if end == -1 else values[start : end + 1]

    # Set up the test scenario for ttl.
    async def ttl(self, key):
        selected = str(key)
        if selected not in self.values:
            return -2
        return self.expirations.get(selected) or -1

    # Set up the test scenario for expire.
    async def expire(self, key, seconds):
        selected = str(key)
        if selected not in self.values:
            return False
        self.expirations[selected] = int(seconds)
        return True

    # Scan iter.
    async def scan_iter(self, match):
        import fnmatch

        for key in tuple(self.values):
            if fnmatch.fnmatch(key, match):
                yield key


# Regression case: network selector projects hardware fields and reports missing values.
