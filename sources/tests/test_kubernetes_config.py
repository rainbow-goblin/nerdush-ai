"""Validate Kubernetes credentials, scope and organization configuration offline."""

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from nerdush.config import (
    GraphEnrichmentSettings,
    KubernetesClusterSettings,
    KubernetesSettings,
    OrganizationInfrastructureSettings,
    TopologySettings,
    load_settings,
)


def cluster(**updates):
    return {"kubeconfig_file": "/private/kubeconfig", "context": "production", **updates}


def domain_topology(**updates):
    """No host collector or interactive host tool is enabled in this organization."""
    values = dict(
        collectors={"check_mk": False, "kubernetes": True},
        enrichment=GraphEnrichmentSettings(
            standard_file=str(Path(__file__).parents[1] / "YAML/enrichment.yml"),
            source_priority=["kubernetes"], include_inventory_hosts=False,
            concurrency=1, host_timeout_seconds=30, inventory_timeout_seconds=10,
        ),
        kubernetes={"clusters": {"production": cluster()}},
        linux_proc_tools_enabled=False, pfsense_config_enabled=False,
        network_probe_tools_enabled=False, snmp_tools_enabled=False,
        juniper_netconf_enabled=False,
    )
    values.update(updates)
    return TopologySettings(**values)


def test_shipped_kubernetes_policy_is_opt_in_and_preserves_the_external_file_selector(monkeypatch):
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "kubernetes-config-test")
    settings = load_settings(Path(__file__).parents[1] / "config.yml")
    assert not settings.topology.collectors.enabled("kubernetes")
    configured = settings.topology.kubernetes.clusters["evogene-k8s"]
    credential_path = Path(configured.kubeconfig_file)
    assert credential_path == Path("/opt/nerdush/credentials/kubeconfig")
    assert credential_path.is_relative_to("/opt/nerdush")
    assert not credential_path.is_relative_to("/opt/nerdush/bot/code")
    assert configured.context is None
    assert configured.namespaces == []
    raw = yaml.safe_load((Path(__file__).parents[1] / "config.yml").read_text())
    assert set(raw["topology"]["kubernetes"]["clusters"]["evogene-k8s"]) == {
        "name", "kubeconfig_file", "namespaces",
    }
    assert KubernetesSettings().clusters == {}
    assert settings.topology.kubernetes.refresh_interval_seconds == 60
    assert "kubernetes" in settings.topology.enrichment.source_priority


def test_kubernetes_poll_interval_is_independent_and_can_be_disabled():
    assert KubernetesSettings(refresh_interval_seconds=0).refresh_interval_seconds == 0
    assert KubernetesSettings(refresh_interval_seconds=7.5).refresh_interval_seconds == 7.5
    for invalid in (-1, float("inf"), float("nan")):
        with pytest.raises(ValidationError):
            KubernetesSettings(refresh_interval_seconds=invalid)


@pytest.mark.parametrize("updates", [
    {"context": ""}, {"context": "   "},
    {"kubeconfig_file": "relative/config"}, {"kubeconfig_file": ""},
    {"namespaces": ["team", "team"]}, {"namespaces": ["Team"]},
    {"namespaces": ["team/other"]}, {"namespaces": ["a" * 64]},
])
def test_invalid_context_credential_location_or_namespace_is_rejected(updates):
    with pytest.raises(ValidationError):
        KubernetesClusterSettings.model_validate(cluster(**updates))


def test_kubeconfig_is_not_read_during_validation(tmp_path):
    missing = tmp_path / "not-mounted-here"
    value = KubernetesClusterSettings.model_validate(cluster(kubeconfig_file=str(missing)))
    assert value.kubeconfig_file == str(missing)
    assert value.namespaces == []
    assert not missing.exists()


def test_current_context_comes_only_from_the_selected_file(tmp_path, monkeypatch):
    from nerdush.topology2.kubernetes import _client

    selected = tmp_path / "selected"
    selected.write_text(yaml.safe_dump({"apiVersion": "v1", "kind": "Config", "current-context": "selected",
        "clusters": [{"name": "one", "cluster": {"server": "https://selected.invalid"}}],
        "users": [{"name": "reader", "user": {"token": "fixture-token"}}],
        "contexts": [{"name": "selected", "context": {"cluster": "one", "user": "reader"}}]}))
    monkeypatch.setenv("KUBECONFIG", str(tmp_path / "unrelated-ambient-file"))
    policy = KubernetesClusterSettings(kubeconfig_file=str(selected))
    assert policy.context is None
    api = _client(policy)
    try:
        assert api.configuration.host == "https://selected.invalid"
    finally:
        api.close()


@pytest.mark.parametrize("current", [None, "missing-context"])
def test_missing_current_context_fails_safely_and_explicit_override_still_works(tmp_path, current):
    from nerdush.topology2.kubernetes import AcquisitionError, _client

    selected = tmp_path / "selected"
    document = {"apiVersion": "v1", "kind": "Config",
        "clusters": [{"name": "one", "cluster": {"server": "https://override.invalid"}}],
        "users": [{"name": "reader", "user": {"token": "fixture-token"}}],
        "contexts": [{"name": "override", "context": {"cluster": "one", "user": "reader"}}]}
    if current is not None:
        document["current-context"] = current
    selected.write_text(yaml.safe_dump(document))
    with pytest.raises(AcquisitionError, match="^kubeconfig_authentication_failed$"):
        _client(KubernetesClusterSettings(kubeconfig_file=str(selected)))
    api = _client(KubernetesClusterSettings(kubeconfig_file=str(selected), context="override"))
    try:
        assert api.configuration.host == "https://override.invalid"
    finally:
        api.close()


def test_explicit_namespace_scope_and_cluster_id_are_preserved():
    policy = KubernetesSettings(clusters={"evogene-prod": cluster(namespaces=["team-a", "team-b"])})
    assert policy.clusters["evogene-prod"].namespaces == ["team-a", "team-b"]
    with pytest.raises(ValidationError, match="immutable identifiers"):
        KubernetesSettings(clusters={"bad/id": cluster()})
    with pytest.raises(ValidationError, match="only once"):
        KubernetesSettings(clusters={"first": cluster(), "duplicate": cluster()})


def test_credential_payloads_are_not_part_of_operator_schema():
    with pytest.raises(ValidationError) as error:
        KubernetesClusterSettings.model_validate(cluster(token="private-example-value"))
    assert "private-example-value" not in str(error.value)


def test_enabled_collector_requires_clusters_and_enrichment():
    with pytest.raises(ValidationError, match="configured clusters"):
        TopologySettings(collectors={"kubernetes": True})
    with pytest.raises(ValidationError, match="topology.enrichment"):
        TopologySettings(collectors={"kubernetes": True}, kubernetes={"clusters": {"prod": cluster()}})


def test_kubernetes_only_organization_does_not_require_ansible_paths():
    topology = domain_topology()
    assert not topology.remote_collectors_enabled
    assert not topology.inventory_access_enabled
    assert "runtime_inventory_path" not in topology.model_fields_set
    organization = OrganizationInfrastructureSettings(topology=topology)
    assert organization.topology.kubernetes.clusters["production"].context == "production"


@pytest.mark.parametrize("legacy_users", [[], [7]])
def test_top_level_kubernetes_must_have_an_organization_owner(monkeypatch, legacy_users):
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "kubernetes-owner-test")
    settings = load_settings(Path(__file__).parents[1] / "config.yml")
    data = settings.model_dump()
    data["agent"] = settings.agent  # Preserve loader-compiled, excluded YAML declarations.
    data["organizations"] = {}
    data["telegram"]["users"] = {}
    data["telegram"]["allowed_user_ids"] = legacy_users
    data["topology"] = domain_topology().model_dump()
    data["topology"]["collectors"]["kubernetes"] = True
    with pytest.raises(ValidationError, match="explicit organization owner"):
        type(settings).model_validate(data)


def test_organizations_keep_their_own_kubeconfig_context_and_namespace_scope(monkeypatch):
    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "kubernetes-organizations-test")
    settings = load_settings(Path(__file__).parents[1] / "config.yml")
    data = settings.model_dump()
    data["agent"] = settings.agent
    # Identical local cluster IDs are safe because organization scope remains explicit.
    data["topology"]["collectors"]["kubernetes"] = True
    data["topology"]["kubernetes"]["clusters"] = {
        "production": cluster(kubeconfig_file="/private/evogene", context="evogene-prod", namespaces=["science"]),
    }
    data["organizations"]["other"] = {
        "name": "Other", "infrastructure": {
            "topology": domain_topology(kubernetes={"clusters": {
                "production": cluster(kubeconfig_file="/private/other", context="other-prod", namespaces=["other-team"]),
            }}),
        },
    }
    configured = type(settings).model_validate(data)
    first = configured.for_organization("evogene").topology
    second = configured.for_organization("other").topology
    assert first.kubernetes.clusters["production"].model_dump() == cluster(
        kubeconfig_file="/private/evogene", context="evogene-prod", namespaces=["science"], name=None,
    )
    assert second.kubernetes.clusters["production"].model_dump() == cluster(
        kubeconfig_file="/private/other", context="other-prod", namespaces=["other-team"], name=None,
    )
    assert first.redis_prefix != second.redis_prefix
    assert not second.collectors.check_mk
    assert not second.inventory_access_enabled
