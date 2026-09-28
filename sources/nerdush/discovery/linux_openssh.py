from __future__ import annotations

import configparser
import json
import os
import re
import shlex
import subprocess
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nerdush.config import TopologySettings

_USER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")
_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,253}$")


@dataclass(frozen=True)
class LinuxTarget:
    name: str
    host: str
    user: str = ""
    port: int = 22
    private_key_file: str = ""
    password: str = ""
    ssh_common_args: str = ""


@dataclass(frozen=True)
class SSHCommandResult:
    returncode: int
    stdout: str
    stderr: str
    truncated: bool = False


def inventory_linux_targets(path: str | Path) -> list[LinuxTarget]:
    """Read exact connection candidates only from the generated linux group."""
    return inventory_ssh_targets(path, {"linux"})


def inventory_all_targets(path: str | Path) -> list[LinuxTarget]:
    """Read declared inventory targets for identity-to-address normalization.

    Callers still validate the resolved address against configured internal
    networks; this helper does not grant SSH access or execute a command.
    """

    groups, _children, _variables = _read_inventory(path)
    return inventory_ssh_targets(path, frozenset(groups))


def _read_inventory(
    path: str | Path,
) -> tuple[dict[str, list[str]], dict[str, list[str]], dict[str, dict[str, str]]]:
    """Split one inventory file into groups, child groups and host variables.

    Ansible lets a host be declared once with its variables and then listed by
    bare name in every other group it belongs to. Reading a single section in
    isolation therefore misses the connection variables.
    """
    groups: dict[str, list[str]] = {}
    children: dict[str, list[str]] = {}
    variables: dict[str, dict[str, str]] = {}
    section = ""
    kind = "hosts"
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            header = line[1:-1].strip()
            name, _, suffix = header.partition(":")
            section = name.strip()
            kind = suffix.strip().lower() or "hosts"
            if not section:
                continue
            if kind == "hosts":
                groups.setdefault(section, [])
            elif kind == "children":
                children.setdefault(section, [])
            continue
        if not section:
            continue
        if kind == "children":
            child = line.split()[0].strip()
            if child:
                children.setdefault(section, []).append(child)
            continue
        if kind != "hosts":
            continue
        tokens = shlex.split(line, comments=True)
        if not tokens:
            continue
        groups.setdefault(section, []).append(tokens[0])
        declared = _tokens_to_variables(tokens[1:])
        if declared:
            variables.setdefault(tokens[0], {}).update(declared)
    return groups, children, variables


def _expand_groups(
    group_names: Iterable[str], children: Mapping[str, list[str]]
) -> list[str]:
    """Resolve requested groups into leaf groups, tolerating cyclic parents."""
    resolved: list[str] = []
    seen: set[str] = set()
    queue = [str(name).strip() for name in group_names]
    while queue:
        name = queue.pop(0)
        if not name or name in seen:
            continue
        seen.add(name)
        resolved.append(name)
        queue.extend(children.get(name, []))
    return resolved


def inventory_ssh_targets(
    path: str | Path, group_names: set[str] | frozenset[str]
) -> list[LinuxTarget]:
    """Read exact connection candidates from allow-listed inventory groups."""
    groups, children, variables = _read_inventory(path)
    targets: list[LinuxTarget] = []
    seen: set[str] = set()
    for group in _expand_groups(group_names, children):
        for name in groups.get(group, []):
            if name in seen:
                continue
            seen.add(name)
            declared = variables.get(name, {})
            targets.append(
                LinuxTarget(
                    name=name,
                    host=declared.get("ansible_host", name).strip(),
                    user=declared.get("ansible_user", "").strip(),
                    port=_port(declared.get("ansible_port", "22")),
                    private_key_file=declared.get(
                        "ansible_private_key_file", ""
                    ).strip(),
                    ssh_common_args=declared.get("ansible_ssh_common_args", "").strip(),
                )
            )
    return targets


def resolve_inventory_ssh_target(
    path: str | Path,
    host: str,
    *,
    settings: TopologySettings,
    group_names: set[str] | frozenset[str],
    default_user: str,
    aliases: Iterable[str] = (),
) -> LinuxTarget | None:
    """Resolve verified aliases against explicitly allow-listed inventory groups."""
    needles = {
        str(value).strip().rstrip(".").casefold()
        for value in (host, *aliases)
        if str(value).strip()
    }
    matches = [
        target
        for target in inventory_ssh_targets(path, group_names)
        if needles.intersection(
            {
                target.name.strip().rstrip(".").casefold(),
                target.host.strip().rstrip(".").casefold(),
            }
        )
    ]
    if len(matches) != 1:
        return None
    inventory_target = matches[0]
    resolved = _resolved_inventory_variables(inventory_target.name, settings)
    defaults = _ansible_config_defaults(settings.ansible_config_path)
    target = LinuxTarget(
        name=inventory_target.name,
        host=str(resolved.get("ansible_host") or inventory_target.host).strip(),
        user=str(
            resolved.get("ansible_user")
            or resolved.get("ansible_ssh_user")
            or inventory_target.user
            or defaults.get("remote_user")
            or default_user
        ).strip(),
        port=_port(resolved.get("ansible_port") or inventory_target.port),
        private_key_file=str(
            resolved.get("ansible_private_key_file")
            or inventory_target.private_key_file
            or defaults.get("private_key_file")
            or ""
        ).strip(),
        password=str(
            resolved.get("ansible_password") or resolved.get("ansible_ssh_pass") or ""
        ),
        ssh_common_args=" ".join(
            item
            for item in (
                settings.linux_ssh_common_args.strip(),
                inventory_target.ssh_common_args,
                str(resolved.get("ansible_ssh_common_args") or "").strip(),
            )
            if item
        ),
    )
    _validate_target(target)
    return target


def resolve_linux_target(
    path: str | Path,
    host: str,
    *,
    settings: TopologySettings,
    aliases: Iterable[str] = (),
) -> LinuxTarget | None:
    """Resolve one exact host using its existing Ansible connection policy.

    ``[linux]`` remains the preferred classification, but generated inventories
    commonly group Linux servers by environment or role instead.  The caller has
    already resolved the canonical topology identity and supplies its verified
    aliases, so falling back to all declared inventory groups does not turn DNS
    or a scan result into SSH authorization.
    """
    selected = resolve_inventory_ssh_target(
        path,
        host,
        settings=settings,
        group_names={"linux"},
        default_user=settings.linux_ssh_default_user,
        aliases=aliases,
    )
    if selected is not None:
        return selected
    groups, _children, _variables = _read_inventory(path)
    return resolve_inventory_ssh_target(
        path,
        host,
        settings=settings,
        group_names=frozenset(groups),
        default_user=settings.linux_ssh_default_user,
        aliases=aliases,
    )


def execute_ssh_command(
    target: LinuxTarget,
    command: str,
    *,
    settings: TopologySettings,
    timeout_seconds: float | None = None,
    max_output_bytes: int | None = None,
) -> SSHCommandResult:
    """Execute one caller-built fixed command through the system OpenSSH binary."""
    _validate_target(target)
    selected_timeout = float(
        timeout_seconds or settings.linux_proc_tool_timeout_seconds
    )
    selected_limit = int(max_output_bytes or settings.linux_ssh_max_output_bytes)
    ssh_command = _ssh_command(target, settings=settings)
    ssh_command.extend([f"{target.user}@{target.host}", command])

    environment = os.environ.copy()
    environment["LC_ALL"] = "C"
    try:
        if target.password:
            with tempfile.TemporaryDirectory(
                prefix="nerdush-ssh-askpass-"
            ) as private_dir:
                _configure_askpass(Path(private_dir), target.password, environment)
                completed = _run_ssh(
                    ssh_command,
                    environment=environment,
                    timeout_seconds=selected_timeout,
                )
        else:
            completed = _run_ssh(
                ssh_command,
                environment=environment,
                timeout_seconds=selected_timeout,
            )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"OpenSSH Linux diagnostic timed out after {selected_timeout:g}s"
        ) from exc

    stdout, stdout_truncated = _bounded_text(completed.stdout, selected_limit)
    stderr, stderr_truncated = _bounded_text(
        completed.stderr, min(selected_limit, 8192)
    )
    return SSHCommandResult(
        returncode=int(completed.returncode),
        stdout=stdout,
        stderr=stderr,
        truncated=stdout_truncated or stderr_truncated,
    )


def execute_local_command(
    command: str,
    *,
    timeout_seconds: float,
    max_output_bytes: int,
) -> SSHCommandResult:
    """Execute one internally constructed bounded probe in the Nerdush container."""
    try:
        completed = subprocess.run(
            ["/bin/sh", "-c", command],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=float(timeout_seconds),
            env={**os.environ, "LC_ALL": "C"},
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"local network probe timed out after {timeout_seconds:g}s"
        ) from exc
    stdout, stdout_truncated = _bounded_text(completed.stdout, max_output_bytes)
    stderr, stderr_truncated = _bounded_text(
        completed.stderr, min(max_output_bytes, 8192)
    )
    return SSHCommandResult(
        returncode=int(completed.returncode),
        stdout=stdout,
        stderr=stderr,
        truncated=stdout_truncated or stderr_truncated,
    )


# Produce resolved inventory variables for discovery observations.
def _resolved_inventory_variables(
    host: str, settings: TopologySettings
) -> dict[str, Any]:
    command = [
        settings.ansible_inventory_binary,
        "-i",
        settings.runtime_inventory_path,
        "--host",
        host,
    ]
    if settings.ansible_vault_vars_path:
        command.extend(["--extra-vars", f"@{settings.ansible_vault_vars_path}"])
    if settings.ansible_vault_password_file:
        command.extend(["--vault-password-file", settings.ansible_vault_password_file])
    environment = os.environ.copy()
    environment["ANSIBLE_NOCOLOR"] = "1"
    if settings.ansible_config_path:
        environment["ANSIBLE_CONFIG"] = settings.ansible_config_path
    try:
        completed = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=float(settings.linux_inventory_resolve_timeout_seconds),
            env=environment,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if completed.returncode != 0:
        return {}
    try:
        result = json.loads(completed.stdout)
    except json.JSONDecodeError:
        return {}
    return result if isinstance(result, dict) else {}


# Produce ansible config defaults for discovery observations.
def _ansible_config_defaults(path: str | None) -> dict[str, str]:
    if not path or not Path(path).is_file():
        return {}
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read(path, encoding="utf-8")
    except (configparser.Error, OSError):
        return {}
    if not parser.has_section("defaults"):
        return {}
    defaults = {
        key: parser.get("defaults", key, fallback="").strip()
        for key in ("remote_user", "private_key_file")
    }
    # Ansible resolves a relative private_key_file against the directory holding
    # ansible.cfg. Reading it literally turns a working Ansible configuration
    # into a missing-key failure.
    key_file = defaults.get("private_key_file", "")
    if key_file:
        defaults["private_key_file"] = str(
            (Path(path).parent / Path(key_file).expanduser()).resolve()
            if not Path(key_file).expanduser().is_absolute()
            else Path(key_file).expanduser()
        )
    return defaults


_KEX_ALGORITHMS = (
    "diffie-hellman-group1-sha1,"
    "curve25519-sha256,"
    "curve25519-sha256@libssh.org,"
    "ecdh-sha2-nistp256,"
    "ecdh-sha2-nistp384,"
    "ecdh-sha2-nistp521,"
    "diffie-hellman-group-exchange-sha256,"
    "diffie-hellman-group16-sha512,"
    "diffie-hellman-group18-sha512,"
    "diffie-hellman-group14-sha256,"
    "diffie-hellman-group14-sha1"
)


# Handle the Telegram /_ssh command.
def _ssh_command(target: LinuxTarget, *, settings: TopologySettings) -> list[str]:
    command = [
        settings.linux_ssh_binary,
        "-T",
        "-o",
        f"ConnectTimeout={max(1, int(settings.linux_ssh_connect_timeout_seconds))}",
        "-o",
        "ServerAliveInterval=5",
        "-o",
        "ServerAliveCountMax=1",
        "-o",
        "NumberOfPasswordPrompts=1",
        # A changed key must not stall a scheduled connection waiting for an
        # answer nobody is there to give. Machine identity is confirmed after
        # the connection instead, from the hardware uuid.
        "-o",
        "StrictHostKeyChecking=no",
        # Older switches and appliances in this estate still offer legacy
        # algorithms; refusing them turns a reachable device into a timeout.
        "-o",
        "HostKeyAlgorithms=+ssh-dss",
        "-o",
        "PubkeyAcceptedKeyTypes=+ssh-rsa",
        "-o",
        f"KexAlgorithms={_KEX_ALGORITHMS}",
    ]
    if target.password:
        command.extend(
            [
                "-o",
                "BatchMode=no",
                "-o",
                "PreferredAuthentications=publickey,keyboard-interactive,password",
            ]
        )
    else:
        command.extend(
            [
                "-o",
                "BatchMode=yes",
                "-o",
                "PreferredAuthentications=publickey",
            ]
        )
    if target.private_key_file:
        command.extend(["-o", "IdentitiesOnly=yes", "-i", target.private_key_file])
    command.extend(["-p", str(target.port)])
    if target.ssh_common_args:
        command.extend(shlex.split(target.ssh_common_args))
    return command


# Run ssh.
def _run_ssh(
    command: list[str], *, environment: dict[str, str], timeout_seconds: float
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=float(timeout_seconds),
        env=environment,
    )


# Configure askpass.
def _configure_askpass(
    directory: Path, password: str, environment: dict[str, str]
) -> None:
    password_file = directory / "password"
    helper = directory / "askpass"
    password_file.write_text(password, encoding="utf-8")
    helper.write_text(
        '#!/bin/sh\nexec /bin/cat "$NERDUSH_SSH_PASSWORD_FILE"\n',
        encoding="utf-8",
    )
    password_file.chmod(0o600)
    helper.chmod(0o700)
    environment.update(
        {
            "DISPLAY": "nerdush-askpass",
            "SSH_ASKPASS": str(helper),
            "SSH_ASKPASS_REQUIRE": "force",
            "NERDUSH_SSH_PASSWORD_FILE": str(password_file),
        }
    )


# Produce tokens to variables for discovery observations.
def _tokens_to_variables(tokens: list[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for token in tokens:
        if "=" in token:
            key, value = token.split("=", 1)
            result[key] = value
    return result


# Produce port for discovery observations.
def _port(value: Any) -> int:
    try:
        port = int(value)
    except (TypeError, ValueError):
        return 22
    return port if 1 <= port <= 65_535 else 22


class LinuxConnectionConfigError(RuntimeError):
    """One machine cannot be reached because its connection setup is wrong.

    Carries a machine-readable code so the failure reaches the person naming
    the actual cause, instead of collapsing into a generic tool failure.
    """

    # Initialize LinuxConnectionConfigError from the supplied settings and collaborators.
    def __init__(self, code: str, detail: str, *, host: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.host = host


# Validate target.
def _validate_target(target: LinuxTarget) -> None:
    if not _USER_RE.fullmatch(target.user):
        raise LinuxConnectionConfigError(
            "linux_invalid_ssh_user",
            f"invalid SSH user {target.user!r}",
            host=target.name,
        )
    if not _HOST_RE.fullmatch(target.host) or target.host.startswith("-"):
        raise LinuxConnectionConfigError(
            "linux_invalid_ssh_address",
            f"invalid SSH address {target.host!r}",
            host=target.name,
        )
    if target.private_key_file and not Path(target.private_key_file).is_file():
        raise LinuxConnectionConfigError(
            "linux_private_key_missing",
            f"configured private key does not exist: {target.private_key_file}",
            host=target.name,
        )


# Format the bounded text from value and max_bytes.
def _bounded_text(value: str, max_bytes: int) -> tuple[str, bool]:
    encoded = str(value or "").encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return encoded.decode("utf-8", errors="replace"), False
    return encoded[:max_bytes].decode("utf-8", errors="replace"), True
