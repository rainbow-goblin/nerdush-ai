"""Bounded Ansible facts collector; old graph orchestration has been retired."""

from __future__ import annotations

import json
import shlex
import tempfile
from pathlib import Path
from typing import Any

from .linux_openssh import inventory_ssh_targets
from .netconf_openssh import collect_inventory_juniper_facts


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
