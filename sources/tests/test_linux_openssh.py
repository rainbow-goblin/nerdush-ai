from pathlib import Path
from unittest.mock import patch

from nerdush.config import TopologySettings
from nerdush.discovery.linux_openssh import (
    LinuxTarget,
    execute_ssh_command,
    inventory_ssh_targets,
    resolve_linux_target,
)


def test_direct_ssh_uses_key_and_never_embeds_password(tmp_path: Path) -> None:
    key = tmp_path / "id_rsa"
    key.write_text("private", encoding="utf-8")
    target = LinuxTarget(
        "node1",
        "192.0.2.10",
        user="root",
        private_key_file=str(key),
        password="do-not-leak",
    )
    captured = {}

    def run(command, **kwargs):
        captured["command"] = command
        captured["environment"] = kwargs["environment"]
        return type("Completed", (), {"returncode": 0, "stdout": "ok", "stderr": ""})()

    with patch("nerdush.discovery.linux_openssh._run_ssh", side_effect=run):
        result = execute_ssh_command(
            target, "printf fixed", settings=TopologySettings()
        )

    assert result.stdout == "ok"
    assert captured["command"][-2:] == ["root@192.0.2.10", "printf fixed"]
    assert "IdentitiesOnly=yes" in captured["command"]
    assert "do-not-leak" not in " ".join(captured["command"])
    assert "do-not-leak" not in str(captured["environment"])


def test_verified_topology_alias_resolves_only_to_allowlisted_linux_target(
    tmp_path: Path,
) -> None:
    inventory = tmp_path / "hosts"
    inventory.write_text(
        "[linux]\nworker4 ansible_host=192.168.21.4\n\n"
        "[juniper_netconf]\nworker4-hpc ansible_host=192.168.72.4\n",
        encoding="utf-8",
    )
    target = resolve_linux_target(
        inventory,
        "worker4-hpc",
        aliases=("worker4", "worker4.hpc.ocp4.internal", "192.168.21.4"),
        settings=TopologySettings(),
    )

    assert target is not None
    assert target.name == "worker4"
    assert target.host == "192.168.21.4"


def test_verified_aliases_fail_closed_when_linux_inventory_is_ambiguous(
    tmp_path: Path,
) -> None:
    inventory = tmp_path / "hosts"
    inventory.write_text(
        "[linux]\nnode-a ansible_host=192.0.2.10\nnode-b ansible_host=192.0.2.11\n",
        encoding="utf-8",
    )

    assert (
        resolve_linux_target(
            inventory,
            "canonical",
            aliases=("node-a", "node-b"),
            settings=TopologySettings(),
        )
        is None
    )


def test_child_group_declaration_resolves_to_member_hosts(tmp_path):
    """A parent group must expose the same hosts as a literal section."""
    inventory = tmp_path / "ansible-hosts"
    inventory.write_text(
        "[managed]\n"
        "worker1-hpc ansible_host=192.168.72.1\n"
        "spare1 ansible_host=192.168.72.9\n"
        "\n"
        "[production]\n"
        "worker1-hpc\n"
        "\n"
        "[unmonitored]\n"
        "spare1\n"
        "\n"
        "[linux:vars]\n"
        "ansible_user=ignored\n"
        "\n"
        "[linux:children]\n"
        "production\n"
        "unmonitored\n",
        encoding="utf-8",
    )
    targets = inventory_ssh_targets(inventory, {"linux"})
    assert [(item.name, item.host) for item in targets] == [
        ("worker1-hpc", "192.168.72.1"),
        ("spare1", "192.168.72.9"),
    ]


def test_cyclic_child_declaration_terminates(tmp_path):
    inventory = tmp_path / "ansible-hosts"
    inventory.write_text(
        "[a]\nnode1 ansible_host=10.0.0.1\n\n[a:children]\nb\n\n[b:children]\na\n",
        encoding="utf-8",
    )
    assert [item.name for item in inventory_ssh_targets(inventory, {"a"})] == ["node1"]
