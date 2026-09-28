"""Field predicates settle a fleet search without guessing absent inventory."""

import json

from nerdush.agent.context_broker import SemanticPredicate
from nerdush.agent.semantic_projection import project_semantic_payload
from nerdush.agent.semantic_query import evaluate_semantic_query
from nerdush.semantic_catalog import SemanticFieldCatalog


# Regression case: device search preserves identity and three valued coverage.
def test_device_search_preserves_identity_and_three_valued_coverage() -> None:
    catalog = SemanticFieldCatalog.load_default()
    view = project_semantic_payload(
        {"results": [
            {"host": "match", "values": {},
             "enumerations": {"ansible_devices": ["nvme0n1", "sda"]}},
            {"host": "absent", "values": {},
             "enumerations": {"ansible_devices": ["sda"]}},
            {"host": "unknown", "values": {}},
        ]},
        catalog=catalog, fields=["host.storage.device.name"],
        targets=["match", "absent", "unknown"], source_tier="redis",
    )
    outcome = evaluate_semantic_query(
        view, catalog=catalog,
        predicates=[SemanticPredicate(field="host.storage.device.name",
                                      operator="contains", value="nvme")],
        targets=["match", "absent", "unknown"],
    )
    assert outcome.status == {"match": "matched", "absent": "absent",
                              "unknown": "unknown"}
    assert ("absent", "host.storage.device.name") in outcome.projection.covered
    assert ("unknown", "host.storage.device.name") not in outcome.projection.covered
    payload = json.loads(outcome.projection.payload)
    assert payload["selection"]["matched_hosts"] == ["match"]
    assert payload["observations"][0]["devices"] == [
        {"device": "nvme0n1", "value": "nvme0n1"}
    ]
    assert "sda" not in outcome.projection.payload


# Regression case: numeric filter closes negative when value is known.
def test_numeric_filter_closes_negative_when_value_is_known() -> None:
    catalog = SemanticFieldCatalog.load_default()
    view = project_semantic_payload(
        {"hosts": [
            {"canonical_host": "small", "memory_mb": 24000},
            {"canonical_host": "large", "memory_mb": 1024000},
            {"canonical_host": "unknown"},
        ]}, catalog=catalog, fields=["host.memory.total"],
        targets=["small", "large", "unknown"], source_tier="redis",
    )
    outcome = evaluate_semantic_query(
        view, catalog=catalog,
        predicates=[SemanticPredicate(field="host.memory.total", operator="gt",
                                      value=300, unit="GB")],
        targets=["small", "large", "unknown"],
    )
    assert outcome.status == {"small": "absent", "large": "matched",
                              "unknown": "unknown"}
    assert [row["host"] for row in json.loads(outcome.projection.payload)["observations"]] == ["large"]


# Regression case: multiple conditions must match the same device.
def test_multiple_conditions_must_match_the_same_device() -> None:
    catalog = SemanticFieldCatalog.load_default()
    view = project_semantic_payload(
        {"results": [{
            "host": "node", "enumerations": {"ansible_devices": ["sda", "nvme0n1"]},
            "values": {
                "ansible_devices.sda.model": "Samsung",
                "ansible_devices.sda.vendor": "Other",
                "ansible_devices.nvme0n1.model": "Other",
                "ansible_devices.nvme0n1.vendor": "Samsung",
            },
        }]},
        catalog=catalog, source_tier="redis", targets=["node"],
        fields=["host.storage.device.model", "host.storage.device.vendor"],
    )
    outcome = evaluate_semantic_query(
        view, catalog=catalog, targets=["node"], predicates=[
            SemanticPredicate(field="host.storage.device.model", operator="eq", value="Samsung"),
            SemanticPredicate(field="host.storage.device.vendor", operator="eq", value="Samsung"),
        ],
    )
    assert outcome.status == {"node": "absent"}
    assert json.loads(outcome.projection.payload)["observations"] == []


# Regression case: missing attribute in enumerated inventory stays unknown.
def test_missing_attribute_in_enumerated_inventory_stays_unknown() -> None:
    catalog = SemanticFieldCatalog.load_default()
    view = project_semantic_payload(
        {"results": [{
            "host": "node", "enumerations": {"ansible_devices": ["sda", "sdb"]},
            "values": {"ansible_devices.sda.model": "Other"},
        }]}, catalog=catalog, source_tier="redis", targets=["node"],
        fields=["host.storage.device.model"],
    )
    outcome = evaluate_semantic_query(
        view, catalog=catalog, targets=["node"],
        predicates=[SemanticPredicate(field="host.storage.device.model",
                                      operator="contains", value="Samsung")],
    )
    assert outcome.status == {"node": "unknown"}
    assert ("node", "host.storage.device.model") not in outcome.projection.covered
