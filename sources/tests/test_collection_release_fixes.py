"""Regression cases for source-shaped values, failure isolation and final quality."""
from types import SimpleNamespace

import pytest

from nerdush.topology2.catalogue import default_catalogue
from nerdush.topology2.enrichment import EnrichmentPass
from nerdush.topology2.enrichment_projection import BranchObservation
from nerdush.topology2.model import Fragment
from nerdush.topology2.normalization import normalize
from nerdush.topology2.quality import field_issue_resolved

from test_graph_enrichment import standard as standard


@pytest.mark.parametrize("value,expected", [(1500, 1500), ("1500", 1500), ("9000", 9000), ("16384", 16384)])
def test_freebsd_integer_mtu_text_has_the_same_canonical_value(value, expected):
    result = normalize({"name": "ix0", "mtu": value}, "Interface",
        default_catalogue().declaration, source="ansible.interface", platform="freebsd")
    assert result.value["mtu"] == expected
    assert type(result.value["mtu"]) is int


@pytest.mark.parametrize("value", [True, 1500.5, "1500.5", "9000 bytes", "0", "-1"])
def test_fractional_or_nonpositive_mtu_is_never_rounded_into_evidence(value):
    result = normalize({"name": "ix0", "mtu": value}, "Interface",
        default_catalogue().declaration, source="ansible.interface", platform="freebsd")
    assert "mtu" not in result.value and result.issues


@pytest.mark.parametrize("path", ["hardware.environment", "network.routes", "os.uptime"])
def test_failed_source_placeholder_does_not_become_a_branch_write(standard, path):
    enrichment = EnrichmentPass(standard, SimpleNamespace(source_priority=["netconf"]))
    enrichment.observations[("switch", "netconf", path)] = BranchObservation(
        "netconf", path, {}, None, "2026-10-18T10:00:00Z", False,
        ["netconf_ssh_authentication_failed"], "failed")
    fragment = Fragment(asset="", path=path, state="absent", function="fixture",
        observed_at="2026-10-18T10:00:00Z")
    assert enrichment.compose("switch", fragment) is fragment


def test_a_repaired_mac_changes_final_quality_without_hiding_source_damage():
    issue = "Port.xe-0/0/6.mac: not a complete unicast MAC: incomplete or malformed format"
    final = {"xe-0/0/6": {"name": "xe-0/0/6", "mac": "38:4f:49:60:4b:09"}}
    declaration = default_catalogue().declaration
    assert field_issue_resolved(issue, final, declaration)
    assert not field_issue_resolved(issue, {"xe-0/0/6": {"name": "xe-0/0/6"}}, declaration)
    assert not field_issue_resolved("netconf_ssh_timeout", final, declaration)
