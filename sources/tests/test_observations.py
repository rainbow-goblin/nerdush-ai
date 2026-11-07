"""Source age, explicit gaps and exact provenance through the active result lifecycle."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest
from answer_contract import (
    AnswerContent,
    AnswerDraft,
    Column,
    Presentation,
    render_answer,
)
from nerdush.config import PresentationSettings
from nerdush.observations.adapters import (
    normalize_result,
    observe_value,
    resolve_origin,
)
from nerdush.observations.records import ObservationSettings, Origin
from nerdush.telegram.paging import PendingReply
from test_topology2_query import environment as environment  # noqa: PLC0414


def test_selection_counts_exclude_declared_unknowns_without_losing_zero_or_false():
    from nerdush.observations.facts import selection_facts
    result = {"rows": [{"server": "", "value": 0, "enabled": False},
                       {"server": None, "value": None, "enabled": None},
                       {"server": "", "value": 64, "enabled": True}],
              "column_semantics": {"server": {"unknown_values": [""]}}}
    facts = selection_facts(result)
    assert facts["known"] == {"server": 0, "value": 2, "enabled": 2}
    assert facts["distinct"] == {"server": 0, "value": 2, "enabled": 2}
    assert facts["numeric"]["value"] == {"known": 2, "unknown": 1, "sum": 64, "min": 0, "max": 64}
    assert "enabled" not in facts["numeric"]


def test_numeric_facts_use_full_exact_values_and_resolve_dotted_column_names():
    from nerdush.observations.facts import selection_facts
    from nerdush.presentation.answer import fact_value, scalar_fact_paths
    result = {"rows": [{"memory.bytes": value * 2**30} for value in [64, 256]],
              "preview": {"rows": 1}, "column_semantics": {"memory.bytes": {"unit": "bytes"}}}
    result["facts"] = selection_facts(result)
    path = "facts.numeric.memory.bytes.sum"
    assert path in scalar_fact_paths(result)
    assert fact_value(result, path) == 320 * 2**30
    assert fact_value(result, "rows.0.memory.bytes") == 64 * 2**30
    decimal = selection_facts({"rows": [{"amount": {"decimal": "0.1"}},
                                        {"amount": {"decimal": "0.2"}}]})
    assert decimal["numeric"]["amount"]["sum"] == {"decimal": "0.3"}
    assert "numeric" in selection_facts({"rows": []})
    for value in [float("inf"), float("nan"), {"decimal": "Infinity"}, {"decimal": "invalid"}, "64"]:
        assert not selection_facts({"rows": [{"amount": value}]})["numeric"]
    assert not selection_facts({"rows": [{"amount": 1e308}, {"amount": 1e308}]})["numeric"]


def test_cache_retention_does_not_establish_source_freshness():
    now = datetime(2026, 10, 7, tzinfo=UTC)
    origin = Origin(
        evidence_id="read",
        source="ssh",
        attempted_at=now.isoformat(),
        source_observed_at=(now - timedelta(seconds=600)).isoformat(),
        acquisition="cache",
        cache_ttl_seconds=3600,
        freshness_max_age_seconds=300,
    )
    assert origin.freshness(now) == ("stale", 600)
    assert origin.freshness(now + timedelta(seconds=60)) == ("stale", 660)


def test_native_command_freshness_is_per_characteristic_without_retiming():
    checked = datetime.now(UTC) - timedelta(hours=13)
    policy = ObservationSettings(freshness_max_age_seconds={'livestatus': 300},
        source_command_max_age_seconds={'livestatus': {'check_mk_active-cmk_inv': 86400}})
    result = normalize_result({'source': 'livestatus', 'rows': [
        {'check_command': 'check_mk_active-cmk_inv!args', 'last_check': checked.timestamp(), 'state': 0},
        {'check_command': 'check-mk', 'last_check': checked.timestamp(), 'state': 0}]}, policy)
    origins = [resolve_origin(result['observations']['groups'], observe_value(result, index, 'state').evidence_ids[0])
               for index in range(2)]
    assert [origin.freshness()[0] for origin in origins] == ['fresh', 'stale']
    assert origins[0].source_observed_at == origins[1].source_observed_at == checked.isoformat()
    assert origins[0].freshness(checked + timedelta(days=1))[0] == 'stale'
    with pytest.raises(ValueError, match='positive finite'):
        ObservationSettings(source_command_max_age_seconds={'livestatus': {'native': -1}})


def test_per_cell_refresh_keeps_unoverridden_columns_in_freshness_counts():
    from nerdush.observations.facts import selection_facts
    from nerdush.observations.lineage import selected_evidence
    now = datetime.now(UTC)
    groups = {key: Origin(key, 'livestatus', now.isoformat(),
                         source_observed_at=(now - timedelta(seconds=age)).isoformat(),
                         freshness_max_age_seconds=300).as_dict()
              for key, age in [('old', 600), ('new', 10)]}
    contract = {'groups': groups, 'default_evidence_ids': ['old'],
                'row_overrides': {'0': {'cells': {'state': {'evidence_ids': ['new']}}}}}
    result = {'rows': [{'name': 'alpha', 'state': 0}], 'observations': contract}
    assert selected_evidence(contract, 1, rows=result['rows']) == {'old', 'new'}
    assert selection_facts(result)['observation_rows']['mixed'] == 1
    contract['row_overrides']['0']['cells']['name'] = {'evidence_ids': ['new']}
    assert selected_evidence(contract, 1, rows=result['rows']) == {'new'}
    assert selection_facts(result)['observation_rows']['fresh'] == 1
    assert 'old' in contract['groups']


def test_snapshot_publish_time_is_not_inventory_observation_time():
    result = normalize_result(
        {
            "source": "topology",
            "collected_at": datetime.now(UTC).isoformat(),
            "rows": [{"host": "node1", "ram_bytes": 0}],
            "query_complete": True,
        }
    )
    origin = Origin(**next(iter(result["observations"]["groups"].values())))
    assert origin.acquisition == "resident" and origin.freshness() == ("unknown", None)
    assert observe_value(result, 0, "ram_bytes").value == 0
    assert observe_value(result, 0, "ram_bytes").availability == "present"


def test_unknown_unrequested_and_source_failed_are_distinct():
    result = normalize_result(
        {"rows": [{"host": "node1", "gpu": None}], "query_complete": True}
    )
    assert observe_value(result, 0, "gpu").availability == "unknown"
    assert observe_value(result, 0, "nvme").availability == "not_requested"
    failed = normalize_result(
        {"source": "ssh", "error": "timeout after 10s", "query_complete": False}
    )
    record = observe_value(failed, 0, "zfs.health")
    assert record.value is None and record.availability == "source_failed"
    assert record.reason == "timeout after 10s" and record.evidence_ids
    origin = next(iter(failed["observations"]["groups"].values()))
    assert origin["attempted_at"] and origin["source_observed_at"] is None


async def test_row_check_times_survive_preview_filter_sort_and_aggregate(environment):
    service = environment[0]
    service.observation_policy = ObservationSettings(
        freshness_max_age_seconds={"livestatus": 300}
    )
    now = datetime.now(UTC).timestamp()
    rows = [
        {"host": "old", "last_check": now - 600, "n": 1},
        {"host": "new", "last_check": now - 10, "n": 2},
        {"host": "last", "last_check": now - 30, "n": 3},
    ]
    preview = service.retain_report(
        {"source": "livestatus", "rows": rows, "query_complete": True}, scope="turn"
    )
    original = deepcopy(service.result(preview["result_ref"], scope="turn"))
    assert preview["observations"]["selection"]["selected_rows"] == 3
    assert len(preview["observations"]["row_overrides"]) == len(preview["rows"])
    selected = await service.query(
        {
            "operation": "result",
            "result_ref": preview["result_ref"],
            "query": "GET result\nColumns: host AS server, n\nFilter: n > 1\nOrderBy: n desc",
        },
        scope="turn",
    )
    full = service.result(selected["result_ref"], scope="turn")
    assert full["rows"] == [{"server": "last", "n": 3}, {"server": "new", "n": 2}]
    ref = full["observations"]["row_overrides"]["0"]["evidence_ids"][0]
    assert (
        full["observations"]["groups"][ref]["source_observed_at"]
        == original["observations"]["groups"][
            original["observations"]["row_overrides"]["2"]["evidence_ids"][0]
        ]["source_observed_at"]
    )
    summary = await service.query(
        {
            "operation": "result",
            "result_ref": preview["result_ref"],
            "query": "GET result\nStats: sum n AS total",
        },
        scope="turn",
    )
    assert summary["rows"] == [{"total": 6}]
    assert len(summary["observations"]["row_overrides"]["0"]["evidence_ids"]) == 3
    assert service.result(preview["result_ref"], scope="turn") == original


async def test_mixed_source_join_keeps_both_origins_and_missing_value(environment):
    service = environment[0]
    inventory = service.retain_report(
        {
            "source": "topology",
            "rows": [{"host": "a"}, {"host": "b"}],
            "query_complete": True,
        },
        scope="turn",
    )
    live = service.retain_report(
        {
            "source": "livestatus",
            "rows": [{"host": "a", "cpu": 40, "last_check": 1791240000}],
            "query_complete": True,
        },
        scope="turn",
    )
    result = await service.query(
        {
            "operation": "result",
            "result_ref": inventory["result_ref"],
            "combine": {
                "result_ref": live["result_ref"],
                "how": "left",
                "on": [{"left": "host", "right": "host"}],
            },
            "query": "GET result\nColumns: left.host AS host, right.cpu AS cpu\nOrderBy: host",
        },
        scope="turn",
    )
    full = service.result(result["result_ref"], scope="turn")
    assert {
        resolve_origin(full["observations"]["groups"], ref).source
        for ref in full["observations"]["row_overrides"]["0"]["evidence_ids"]
    } == {"topology", "livestatus"}
    assert observe_value(full, 1, "cpu").availability == "unknown"
    assert observe_value(full, 1, "cpu").value is None


async def test_selected_limit_keeps_matched_total_separate_from_delivery(environment):
    service = environment[0]
    result = await service.query(
        {"query": "GET hosts\nColumns: name\nLimit: 1"}, scope="turn"
    )
    selection = result["observations"]["selection"]
    assert selection["selected_rows"] == 1 and selection["matched_rows"] == 3
    answer = render_answer(
        AnswerDraft(
            content=AnswerContent(),
            presentation=Presentation(result_refs=[result["result_ref"]]),
        ),
        service,
        scope="turn",
    )
    assert "Matched rows: 3; Selected rows: 1" in answer


def test_rounding_cannot_hide_real_memory_differences_or_merge_distinct_properties():
    rows = [
        {"host": f"node{i}", "usable": value, "installed": 412316860416}
        for i, value in enumerate([404339134464, 404339142656, 404339183616], 1)
    ]
    from types import SimpleNamespace

    service = SimpleNamespace(
        result=lambda *args, **kwargs: {"rows": rows, "query_complete": True}
    )
    draft = AnswerDraft(
        content=AnswerContent(),
        presentation=Presentation(
            kind="table",
            result_refs=["ram"],
            columns=[
                Column(key="host", label="Host"),
                Column(key="usable", label="Usable", unit="bytes"),
                Column(key="installed", label="Installed", unit="bytes"),
            ],
        ),
    )
    answer = render_answer(draft, service, scope="turn")
    pending = PendingReply.parse(answer, chunk_size=4000, page_rows=10, width_chars=100)
    assert len({unit.row[1] for unit in pending.units}) == 3
    assert pending.units[0].shared_fields == [(2, "384 GiB")]
    assert pending.units[0].headers == ["Host", "Usable", "Installed"]


def test_same_rounded_numbers_do_not_deduplicate_unrelated_model_table_columns():
    pending = PendingReply.parse(
        "| Host | GPU | NVMe |\n|---|---|---|\n| a | 2 | 2 |\n| b | 4 | 4 |",
        chunk_size=4000,
        page_rows=10,
        width_chars=100,
    )
    assert pending.units[0].headers == ["Host", "GPU", "NVMe"]


def test_appearance_can_be_changed_without_changing_observation_logic():
    now = datetime.now(UTC)
    result = normalize_result(
        {
            "source": "livestatus",
            "rows": [
                {"host": "old", "last_check": (now - timedelta(hours=1)).timestamp()}
            ],
            "query_complete": True,
        },
        ObservationSettings(freshness_max_age_seconds={"livestatus": 60}),
    )
    settings = PresentationSettings()
    settings.message_formats.templates["observations.stale"] = (
        "CUSTOM {source} {label} {age}"
    )
    from types import SimpleNamespace

    answer = render_answer(
        AnswerDraft(
            content=AnswerContent(), presentation=Presentation(result_refs=["r"])
        ),
        SimpleNamespace(result=lambda *args, **kwargs: result),
        scope="turn",
        settings=settings,
    )
    assert "CUSTOM livestatus" in answer


def test_freshness_policy_rejects_invalid_tolerances():
    with pytest.raises(ValueError):
        ObservationSettings(freshness_max_age_seconds={"ssh": -1})


def test_explicit_failed_and_not_applicable_leaves_keep_their_meaning():
    result = normalize_result(
        {
            "source": "ssh",
            "query_complete": False,
            "rows": [
                {
                    "target": "node1",
                    "path": "zfs.health",
                    "value": None,
                    "availability": "source_failed",
                    "reason": "SSH timeout",
                },
                {
                    "target": "node2",
                    "path": "zfs.health",
                    "value": None,
                    "availability": "not_applicable",
                    "reason": "ZFS not installed",
                },
            ],
        }
    )
    failed, absent = (
        observe_value(result, 0, "value"),
        observe_value(result, 1, "value"),
    )
    assert failed.target == "node1" and failed.path == "zfs.health"
    assert failed.availability == "source_failed" and failed.reason == "SSH timeout"
    assert absent.availability == "not_applicable" and absent.value is None


async def test_source_of_joined_cpu_value_is_live_not_inventory(environment):
    service = environment[0]
    left = service.retain_report(
        {"source": "topology", "query_complete": True, "rows": [{"host": "a"}]},
        scope="turn",
    )
    right = service.retain_report(
        {
            "source": "livestatus",
            "query_complete": True,
            "rows": [{"host": "a", "cpu": 40, "last_check": 1791240000}],
        },
        scope="turn",
    )
    result = await service.query(
        {
            "operation": "result",
            "result_ref": left["result_ref"],
            "combine": {
                "result_ref": right["result_ref"],
                "how": "inner",
                "on": [{"left": "host", "right": "host"}],
            },
            "query": "GET result\nColumns: left.host AS host, right.cpu AS cpu",
        },
        scope="turn",
    )
    full = service.result(result["result_ref"], scope="turn")
    value = observe_value(full, 0, "cpu")
    assert {
        resolve_origin(full["observations"]["groups"], key).source
        for key in value.evidence_ids
    } == {"livestatus"}


async def test_explicit_diagnostics_show_unknown_filters_when_query_executes_successfully(
    environment,
):
    service = environment[0]
    result = await service.query(
        {
            "query": "GET hosts.network.interfaces\nColumns: name\nFilter: network_id = lan"
        },
        scope="turn",
    )
    assert result["query_complete"] is True
    assert result["observations"]["selection"]["unknown_filter_inputs"] == 1
    settings = PresentationSettings()
    settings.message_formats = settings.message_formats.model_copy(deep=True)
    settings.message_formats.observation_display["show_source_diagnostics"] = True
    answer = render_answer(
        AnswerDraft(
            content=AnswerContent(),
            presentation=Presentation(result_refs=[result["result_ref"]], purpose="diagnosis"),
        ),
        service,
        scope="turn",
        settings=settings,
    )
    assert "Inputs whose filter could not be evaluated: 1" in answer


def test_paging_recomputes_freshness_instead_of_reusing_the_original_assessment(
    monkeypatch,
):
    from types import SimpleNamespace

    now = datetime.now(UTC)
    result = normalize_result(
        {
            "source": "livestatus",
            "rows": [{"host": "node1", "cpu": 40, "last_check": now.timestamp()}],
            "query_complete": True,
        },
        ObservationSettings(freshness_max_age_seconds={"livestatus": 30}),
    )
    answer = render_answer(
        AnswerDraft(
            content=AnswerContent(), presentation=Presentation(result_refs=["r"])
        ),
        SimpleNamespace(result=lambda *args, **kwargs: result),
        scope="turn",
    )
    pending = PendingReply.parse(answer, chunk_size=4000, page_rows=10, width_chars=100)
    pending.prepare_observation_updates()
    assert pending.observation_fragments == []
    evaluate = Origin.freshness
    monkeypatch.setattr(
        Origin,
        "freshness",
        lambda self, current=None: evaluate(self, now + timedelta(seconds=60)),
    )
    pending.prepare_observation_updates()
    assert (
        "livestatus" in pending.observation_fragments[0]
        and "stale" in pending.observation_fragments[0]
    )
    assert any(
        assessment["freshness"] == "fresh"
        for assessment in result["observations"]["assessments"]["by_evidence"].values()
    )
