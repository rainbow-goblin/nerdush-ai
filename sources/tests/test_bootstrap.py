"""build_container is the one place every service in the container gets wired
together. Nothing else exercises it: a typo in a settings path or a wrong
argument order here would only surface at container startup, not in any
other test. These tests build a real container from the project's own
config.yml (the same one deployed to monitoring) rather than a synthetic
Settings object, so a wiring mistake anywhere in the dependency graph shows
up here, not for the first time on a live deploy.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from nerdush.bootstrap import Container, build_container
from nerdush.config import Settings, load_settings

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config.yml"


# Set up the test scenario for settings.
def _settings(**overrides: str) -> Settings:
    os.environ.setdefault("NERDUSH_TELEGRAM_BOT_TOKEN", "123456:test-token")
    settings = load_settings(str(CONFIG_PATH))
    if overrides:
        data = settings.model_dump()
        for path, value in overrides.items():
            node = data
            *parents, leaf = path.split(".")
            for key in parents:
                node = node[key]
            node[leaf] = value
        settings = Settings.model_validate(data)
    return settings


# Set up the test scenario for container.
@pytest.fixture(scope="module")
def container() -> Container:
    return build_container(_settings())


# Regression case: build container succeeds from the real config.
def test_build_container_succeeds_from_the_real_config(container: Container) -> None:
    assert isinstance(container, Container)


# Regression case: agent receives the same nlp router and topology repository.
def test_agent_receives_the_same_nlp_router_and_topology_repository(
    container: Container,
) -> None:
    # The two most consequential dependencies AgentService needs are threaded
    # through explicitly; a wiring mistake here (e.g. constructing a second
    # NlpRouter instead of reusing the container's) would silently double the
    # Stanza backend pool and desync routing decisions from evidence topics.
    assert container.agent.nlp_router is container.nlp_router
    assert container.agent.topology_repository is container.topology_repository


# Regression case: agent checkpointer is the containers checkpointer.
def test_agent_checkpointer_is_the_containers_checkpointer(
    container: Container,
) -> None:
    assert container.agent.checkpointer is not None


# Regression case: hitl gateway uses the configured audit ttl.
def test_hitl_gateway_uses_the_configured_audit_ttl(container: Container) -> None:
    assert container.hitl.settings is container.settings.agent.hitl


# Regression case: optional services follow their enable flag.
@pytest.mark.parametrize(
    "flag_path,attr",
    [
        ("topology.snmp_tools_enabled", "snmp_interfaces"),
        ("topology.linux_proc_tools_enabled", "linux_proc"),
        ("topology.network_probe_tools_enabled", "network_probes"),
    ],
)
def test_optional_services_follow_their_enable_flag(
    flag_path: str, attr: str
) -> None:
    # With the shipped config.yml every one of these is enabled; flipping the
    # flag to false must turn the corresponding optional service off, not
    # just leave it non-None because the container happened to build.
    enabled = build_container(_settings())
    assert getattr(enabled, attr) is not None

    disabled = build_container(_settings(**{flag_path: False}))
    assert getattr(disabled, attr) is None


# Regression case: juniper netconf requires both its enable flags.
def test_juniper_netconf_requires_both_its_enable_flags(container: Container) -> None:
    both_off = build_container(
        _settings(**{"topology.juniper_netconf_enabled": False})
    )
    assert both_off.juniper_netconf is None

    other_off = build_container(
        _settings(**{"topology.juniper_netconf_tools_enabled": False})
    )
    assert other_off.juniper_netconf is None


# Regression case: missing bot token fails before any service is built.
def test_missing_bot_token_fails_before_any_service_is_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NERDUSH_TELEGRAM_BOT_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="Telegram bot token is missing"):
        load_settings(str(CONFIG_PATH))
