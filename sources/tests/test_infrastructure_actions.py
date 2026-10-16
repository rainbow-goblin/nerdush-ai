"""NLP routes share source fallback, evidence gaps and declarative projections."""

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from nerdush.infrastructure_query.actions import ActionCatalog, InfrastructureActions
from nerdush.standards import load_standard


@pytest.fixture
def catalog():
    return ActionCatalog.load(Path(__file__).parents[1] / "YAML/standards/actions.yml")


@pytest.fixture
def standard():
    """Read the same declarations and configured defaults used at startup."""
    root = Path(__file__).parents[1]
    config = yaml.safe_load((root / "config.yml").read_text(encoding="utf-8"))
    defaults = {**config["agent"]["interface_defaults"], "web_search": config["web_search"]}
    return load_standard(root / config["agent"]["interface_standard_file"], defaults)


class Service:
    """Observe only the public service API used by a deterministic route."""

    def __init__(self, result=None, identities=None):
        self.calls = []
        self.identities = identities or {}
        self.result = result or {"result_ref": "selection:1", "query_complete": True}
        self.standard = SimpleNamespace(normalize_answer=lambda value: value)

    async def resolve_identity(self, selector):
        return self.identities.get(selector, {
            "status": "verified", "canonical_name": selector,
        })

    async def query(self, query, *, scope):
        self.calls.append((query, scope))
        return deepcopy(self.result)


@pytest.mark.asyncio
@pytest.mark.parametrize("action,slots,collection", [
    ("monitoring_summary", {}, "problems"),
    ("host_status", {"host": "node1"}, "hosts"),
    ("host_logs_today", {"host": "node1"}, "syslog"),
    ("compare_hosts", {"host_a": "node1", "host_b": "node2"}, "hosts"),
    ("fleet_resources", {}, "hosts"),
    ("host_group_report", {"selector": "monitoring.service_state"}, "services"),
])
async def test_each_action_uses_one_scoped_query_service_call(catalog, action, slots, collection):
    service = Service()
    draft = await InfrastructureActions(service, catalog).execute(
        [{"action_id": action, "slots": slots}], language="ru", scope="owner"
    )
    assert len(service.calls) == 1
    assert service.calls[0][0].startswith(("MATCH (h:Host)", "CALL infrastructure."))
    from nerdush.config import Topology2QuerySettings
    from nerdush.topology2.cypher_parser import parse
    parse(service.calls[0][0], Topology2QuerySettings())
    assert service.calls[0][1] == "owner"
    assert draft["presentation"]["result_refs"] == ["selection:1"]
    assert "query" not in draft["presentation"]


@pytest.mark.asyncio
async def test_ambiguous_host_lists_alternatives_and_never_guesses(catalog):
    service = Service(identities={"shared": {
        "status": "ambiguous", "alternatives": [
            {"canonical_name": "node1"}, {"canonical_name": "node2"}
        ],
    }})
    draft = await InfrastructureActions(service, catalog).execute(
        [{"action_id": "host_status", "slots": {"host": "shared"}}],
        language="ru", scope="owner"
    )
    assert not service.calls
    assert "node1, node2" in draft["content"]["caveats"][0]
    assert "неоднозначно" in draft["content"]["caveats"][0]


@pytest.mark.asyncio
async def test_failed_syslog_source_keeps_specific_gap_and_partial_result(catalog):
    service = Service(result={
        "result_ref": "partial:1", "query_complete": False, "availability": "unknown",
        "issues": [{"source": "ssh", "code": "source_failed",
                    "message": "node1: SSH connection refused"}],
    })
    draft = await InfrastructureActions(service, catalog).execute(
        [{"action_id": "host_logs_today", "slots": {"host": "node1"}}],
        language="ru", scope="owner"
    )
    query = service.calls[0][0]
    assert query.startswith("CALL infrastructure.collection('syslog'")
    assert "row.host.name AS host" in query
    assert "time_range:'today'" in query and 'host:"node1"' in query
    assert draft["content"]["caveats"] == ["ssh: node1: SSH connection refused"]
    assert draft["presentation"]["result_refs"] == ["partial:1"]
    assert "отсутствуют" not in str(draft)


@pytest.mark.asyncio
async def test_no_syslog_adapter_is_an_unknown_gap_not_graph_absence(catalog):
    service = Service(result={
        "query_complete": False, "availability": "unknown",
        "issues": [{"source": "query", "code": "no_supported_source",
                    "message": "No registered source for syslog"}],
    })
    draft = await InfrastructureActions(service, catalog).execute(
        [{"action_id": "host_logs_today", "slots": {"host": "node1"}}],
        language="ru", scope="owner"
    )
    assert draft["content"]["caveats"] == ["query: No registered source for syslog"]
    assert not draft["presentation"]["result_refs"]


@pytest.mark.asyncio
async def test_comparison_resolves_aliases_and_selects_both_hosts_before_calculation(catalog):
    service = Service(identities={"alias": {"status": "verified", "canonical_name": "node1"}})
    draft = await InfrastructureActions(service, catalog).execute(
        [{"action_id": "compare_hosts", "slots": {"host_a": "alias", "host_b": "node2"}}],
        language="en", scope="owner"
    )
    query = service.calls[0][0]
    assert 'WHERE h.name IN ["node1", "node2"]' in query
    assert "h.hardware.cpu.vcpus AS vcpus" in query
    assert "AS cpu_cores" not in query and "AS cpu_threads" not in query
    assert "state" in query
    assert draft["presentation"]["purpose"] == "comparison"


@pytest.mark.asyncio
async def test_changed_yaml_projection_and_form_reach_the_service(catalog, tmp_path):
    document = deepcopy(catalog.document)
    document["fragments"]["resource_columns"] = "name AS host, platform"
    document["actions"]["fleet_resources"]["presentation"] = {"purpose": "details", "kind": "table"}
    path = tmp_path / "actions.yml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    service = Service()
    draft = await InfrastructureActions(service, ActionCatalog.load(path)).execute(
        [{"action_id": "fleet_resources", "slots": {}}], language="en", scope="owner"
    )
    assert "RETURN name AS host, platform" in service.calls[0][0]
    assert "hardware.cpu" not in service.calls[0][0]
    assert draft["presentation"]["purpose"] == "details"
    assert draft["presentation"]["kind"] == "table"


@pytest.mark.asyncio
async def test_unsupported_group_selector_preserves_successful_prior_action(catalog):
    service = Service()
    draft = await InfrastructureActions(service, catalog).execute([
        {"action_id": "host_status", "slots": {"host": "node1"}},
        {"action_id": "host_group_report", "slots": {"selector": "invented.field"}},
    ], language="en", scope="owner")
    assert len(service.calls) == 1
    assert draft["presentation"]["result_refs"] == ["selection:1"]
    assert "invented.field" in draft["content"]["caveats"][0]


@pytest.mark.asyncio
async def test_bounded_preview_does_not_mean_incomplete_evidence(catalog):
    service = Service(result={
        "result_ref": "full:1", "execution_status": "complete",
        "coverage": {"objects": "complete", "fields": "complete", "predicates": "complete"},
        "preview": {"complete": False},
    })
    draft = await InfrastructureActions(service, catalog).execute(
        [{"action_id": "fleet_resources", "slots": {}}], language="en", scope="owner"
    )
    assert not draft["content"]["caveats"]
    assert draft["presentation"]["result_refs"] == ["full:1"]


def test_live_crit_command_uses_same_query_catalogue(catalog):
    command = catalog.document["commands"]["live_crit"]
    query = command["query"]
    assert query.startswith("CALL infrastructure.problems(")
    assert "severity:'critical'" in query and "actionable:true" in query
    assert "host:$host" in query
    assert command["presentation"] == {"kind": "table", "purpose": "diagnosis"}


@pytest.mark.asyncio
async def test_comparison_explicitly_displays_all_rows_even_if_config_default_hides_them(catalog, standard):
    from nerdush.standards.interface import InterfaceStandard

    defaults = deepcopy(standard.defaults)
    defaults["answer"]["presentation"]["include_rows"] = False
    service = Service()
    service.standard = InterfaceStandard(standard.document, defaults)
    draft = await InfrastructureActions(service, catalog).execute(
        [{"action_id": "compare_hosts", "slots": {"host_a": "node1", "host_b": "node2"}}],
        language="en", scope="owner"
    )
    assert draft.presentation.kind == "table"
    assert draft.presentation.include_rows is True
    assert draft.presentation.preserve_columns is True
    assert draft.presentation.result_refs == ["selection:1"]


def test_catalogue_forms_are_checked_against_shared_standard_at_startup(catalog, standard, tmp_path):
    document = deepcopy(catalog.document)
    document["actions"]["compare_hosts"]["presentation"]["kind"] = "invented_form"
    path = tmp_path / "bad_actions.yml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    with pytest.raises(ValueError, match="invented_form"):
        ActionCatalog.load(path, standard=standard)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_live", [True, False])
async def test_real_engine_comparison_keeps_full_scoped_selection_and_computes_resources(monkeypatch, with_live):
    """Exercise production schema, identity resolution, source merge and retention."""
    from datetime import UTC, datetime

    from nerdush.config import load_settings
    from nerdush.infrastructure_query import InfrastructureQueryService
    from nerdush.topology2.catalogue import default_catalogue
    from nerdush.topology2.livestatus import build_reader
    from nerdush.topology2.model import Snapshot
    from nerdush.topology2.query import GraphQueryService
    from nerdush.topology2.records import Cpu, Hardware, Host, Memory
    from nerdush.topology2.repository import ResidentGraph, Topology2Repository

    class Live:
        async def query(self, query):
            if query.startswith("GET columns"):
                return {"rows": [{"name": name, "type": kind} for name, kind in (
                    ("name", "string"), ("state", "int"), ("last_state_change", "time"),
                    ("plugin_output", "string"), ("last_check", "time"),
                )], "query_complete": True}
            columns = next(line.removeprefix("Columns: ").split()
                           for line in query.splitlines() if line.startswith("Columns: "))
            rows = [{"name": name, "state": 0, "last_check": datetime.now(UTC).timestamp(),
                     "last_state_change": datetime.now(UTC).timestamp(), "plugin_output": "UP"}
                    for name in ("node1", "node2", "node3")]
            return {"rows": [{key: row[key] for key in columns} for row in rows],
                    "source": "livestatus", "query_complete": True}

    monkeypatch.setenv("NERDUSH_TELEGRAM_BOT_TOKEN", "test-token")
    settings = load_settings(Path(__file__).parents[1] / "config.yml").agent
    repository = Topology2Repository(build_reader("/unused", default_catalogue(), timeout_seconds=2))
    hosts = {f"asset:sha256:{index:064x}": Host(
        asset=f"asset:sha256:{index:064x}", name=name, identity_anchor="serial", platform="linux",
        machine_type="physical", criticality="normal", hardware=Hardware(
            memory=Memory(usable_bytes=512),
            cpu=Cpu(model="synthetic", sockets=2, cores_per_socket=8, threads_per_core=2, vcpus=32),
        )) for index, name in enumerate(("node1", "node2", "node3"))}
    repository._resident = ResidentGraph(Snapshot(hosts=hosts), "g1", datetime.now(UTC).isoformat())
    graph = GraphQueryService(repository, settings.topology2_query.model_copy(update={"page_size": 1}),
                              observations=settings.observations)
    graph.begin_scope("owner")
    service = InfrastructureQueryService(graph, Live() if with_live else None, repository, priority=["cache", "checkmk"],
        enabled=lambda _: True, standard=settings.interface_standard,
        settings=settings.infrastructure_query, declaration=settings.e0_declaration)
    draft = await InfrastructureActions(service, settings.action_catalog).execute([
        {"action_id": "compare_hosts", "slots": {"host_a": "node1", "host_b": "node2"}}
    ], language="en", scope="owner")
    assert draft.presentation.result_refs, draft.content.caveats
    full = service.result(draft.presentation.result_refs[0], scope="owner")
    assert [row["host"] for row in full["rows"]] == ["node1", "node2"]
    assert all(row["vcpus"] == 32 for row in full["rows"])
    assert all("cpu_cores" not in row and "cpu_threads" not in row for row in full["rows"])
    if with_live:
        assert all(row["state"] == 0 for row in full["rows"])
    else:
        assert all(row["state"] is None for row in full["rows"])
        assert full["coverage"]["fields"] == "partial"
        assert any(issue["code"] == "no_supported_source" for issue in full["issues"])
        assert draft.content.caveats
    assert draft.presentation.include_rows is True

