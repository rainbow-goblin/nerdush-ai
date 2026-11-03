"""Private Git-backed SSH keys must be usable before any runtime clients start."""

import logging
import os
import stat

import pytest
from nerdush.ssh_keys import secure_private_keys


@pytest.mark.parametrize("header", [
    "OPENSSH PRIVATE KEY", "RSA PRIVATE KEY", "EC PRIVATE KEY",
    "DSA PRIVATE KEY", "PRIVATE KEY", "ENCRYPTED PRIVATE KEY",
])
def test_private_keys_are_secured_without_filename_rules(tmp_path, header, caplog):
    directory = tmp_path / "nested"
    directory.mkdir()
    key = directory / "arbitrary-name"
    key.write_text(f"-----BEGIN {header}-----\nDO_NOT_LOG_PRIVATE_MATERIAL\n")
    key.chmod(0o644)
    with caplog.at_level(logging.INFO, logger="nerdush.ssh_keys"):
        assert secure_private_keys(tmp_path) == 1
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    assert "previous=0644 current=0600" in caplog.text
    assert "DO_NOT_LOG" not in caplog.text


def test_public_keys_known_hosts_and_directories_keep_their_modes(tmp_path):
    for name, text in [("id_rsa.pub", "ssh-rsa PUBLIC"),
                       ("known_hosts", "server ssh-ed25519 PUBLIC"),
                       ("notes", "not a private key")]:
        path = tmp_path / name
        path.write_text(text)
        path.chmod(0o644)
    before = stat.S_IMODE(tmp_path.stat().st_mode)
    assert secure_private_keys(tmp_path) == 0
    assert stat.S_IMODE(tmp_path.stat().st_mode) == before
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o644 for path in tmp_path.iterdir())


def test_already_secured_keys_need_no_write_access(tmp_path, monkeypatch):
    key = tmp_path / "key"
    key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
    key.chmod(0o600)

    def forbidden(*_args):
        raise AssertionError("already correct permissions must need no chmod")

    monkeypatch.setattr(os, "fchmod", forbidden)
    assert secure_private_keys(tmp_path) == 1


def test_permission_failure_is_explicit_and_preserves_the_key(tmp_path, monkeypatch, caplog):
    key = tmp_path / "key"
    content = "-----BEGIN OPENSSH PRIVATE KEY-----\nDO_NOT_LOG_PRIVATE_MATERIAL\n"
    key.write_text(content)
    key.chmod(0o644)

    def denied(*_args):
        raise PermissionError(13, "permission denied")

    monkeypatch.setattr(os, "fchmod", denied)
    with pytest.raises(RuntimeError, match="Cannot set private SSH key permissions"):
        secure_private_keys(tmp_path)
    assert key.read_text() == content
    assert "permission setup failed" in caplog.text and "DO_NOT_LOG" not in caplog.text


def test_missing_optional_directory_is_allowed(tmp_path):
    assert secure_private_keys(tmp_path / "absent") == 0


def test_configured_key_directory_is_secured_before_clients_start(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from nerdush import bootstrap

    key = tmp_path / "configured-key"
    key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
    key.chmod(0o644)
    settings = SimpleNamespace(
        topology=SimpleNamespace(juniper_netconf_private_key_file=str(key)), redis=object())

    class ClientsStarted(Exception):
        pass

    def start_clients(_settings):
        assert stat.S_IMODE(key.stat().st_mode) == 0o600
        raise ClientsStarted

    monkeypatch.setattr(bootstrap.RedisClients, "build", start_clients)
    with pytest.raises(ClientsStarted):
        bootstrap.build_container(settings)


def test_all_organization_key_directories_are_secured_before_clients_start(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from nerdush import bootstrap

    sources = {}
    keys = []
    for owner in ("first", "second"):
        directory = tmp_path / owner
        directory.mkdir()
        key = directory / "configured-key"
        key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
        key.chmod(0o644)
        keys.append(key)
        sources[owner] = SimpleNamespace(topology=SimpleNamespace(juniper_netconf_private_key_file=str(key)))
    settings = SimpleNamespace(organizations=dict.fromkeys(sources), for_organization=sources.__getitem__, redis=object())

    class ClientsStarted(Exception):
        pass

    def start_clients(_settings):
        assert all(stat.S_IMODE(key.stat().st_mode) == 0o600 for key in keys)
        raise ClientsStarted

    monkeypatch.setattr(bootstrap.RedisClients, "build", start_clients)
    with pytest.raises(ClientsStarted):
        bootstrap.build_container(settings)
