"""Keep mount identities and full paths through profiles, paging and native tables."""

from copy import deepcopy

import pytest

from nerdush.presentation.answer import render_answer
from nerdush.telegram.paging import PendingReply
from nerdush.telegram.rich_tables import table_pages
from nerdush.topology2.class_factory import from_mapping
from nerdush.topology2.merge import reindex
from nerdush.topology2.query_common import QueryError
from test_presentation_profiles import draft_for, render, runtime as _runtime


@pytest.fixture
def profile_runtime(monkeypatch):
    return _runtime.__wrapped__(monkeypatch)


def rows():
    root = "/var/lib/kubelet/pods/1b8930c2-e933-49c6-a025-4e75e86a373a/volumes/kubernetes.io~nfs/"
    return [
        {"client": "rack-B", "server": "cpb-store.example.internal", "remote": "/cpbclouds/cpb/airflow/logs",
         "local": root + "cpb-clouds-airflow-logs"},
        {"client": "rack-A", "server": "192.0.2.162", "remote": "/legacy/bioinf_home/hamutale",
         "local": "/home/users/bioinf/hamutale"},
        {"client": "rack-B", "server": "cpb-store.example.internal", "remote": "/cpbclouds/cpb/airflow/logs",
         "local": root.replace("1b8930c2", "9ef62f20") + "cpb-clouds-airflow-logs"},
    ]


def mount_draft(agent, graph, data):
    return draft_for(agent, graph, data, "nfs_mounts", {
        "F0479": "client", "F0481": "server", "F0482": "remote", "F0480": "local",
    })


def pending(answer):
    reply = PendingReply.parse(answer, chunk_size=3400, page_rows=10, width_chars=40)
    reply.rich_available, reply.view_mode = True, "table"
    return reply


def blocks(pages, kind):
    return [block for page in pages if page.rich_message
            for block in page.rich_message["blocks"] if block["type"] == kind]


@pytest.mark.parametrize("language,headers", [
    ("en", ["Server", "Remote path", "Local mount"]),
    ("ru", ["Сервер", "Удалённый путь", "Локальная точка"]),
    ("he", ["שרת", "נתיב מרוחק", "נקודת עיגון מקומית"]),
    ("es", ["Servidor", "Ruta remota", "Montaje local"]),
    ("pt", ["Servidor", "Caminho remoto", "Montagem local"]),
])
def test_mounts_use_owner_headings_and_one_complete_mount_per_row(profile_runtime, language, headers):
    agent, _, _, graph = profile_runtime
    data = rows()
    draft, ref = mount_draft(agent, graph, data)
    source = deepcopy(graph.result(ref, scope="profiles"))
    answer = render(agent, graph, draft, language)
    reply = pending(answer)
    pages = reply.pages(None)
    assert [block["text"] for block in blocks(pages, "heading")] == ["rack-B", "rack-A"]
    tables = blocks(pages, "table")
    assert len(tables) == 2
    assert all([cell["text"] for cell in table["cells"][0]] == headers for table in tables)
    actual = [[cell["text"] for cell in row] for table in tables for row in table["cells"][1:]]
    assert actual == [[data[i][key] for key in ("server", "remote", "local")] for i in (0, 2, 1)]
    assert all("\n" not in value and "…" not in value for row in actual for value in row)
    assert reply.total == 3 and len({row[2] for row in actual}) == 3
    assert graph.result(ref, scope="profiles") == source


@pytest.mark.parametrize("contextual_constants", [False, True])
def test_explicit_owner_heading_survives_single_row_groups_and_constant_policy(profile_runtime, contextual_constants):
    agent, _, _, graph = profile_runtime
    agent.settings.e0.presentation.message_formats.table_rendering.contextual_constants = contextual_constants
    data = [rows()[1], {**rows()[0], "server": rows()[1]["server"], "remote": rows()[1]["remote"]}]
    draft, _ = mount_draft(agent, graph, data)
    pages = pending(render(agent, graph, draft)).pages(None)
    assert [block["text"] for block in blocks(pages, "heading")] == ["rack-A", "rack-B"]
    assert [[cell["text"] for cell in table["cells"][0]] for table in blocks(pages, "table")] == [
        ["Server", "Remote path", "Local mount"], ["Server", "Remote path", "Local mount"]]


@pytest.mark.parametrize("key", ["client", "server", "remote", "local"])
def test_mount_profile_uses_existing_shape_check_for_scalar_only_slots(profile_runtime, key):
    agent, _, _, graph = profile_runtime
    data = rows()
    data[0][key] = [data[0][key], data[2][key]]
    draft, ref = mount_draft(agent, graph, data)
    source = deepcopy(graph.result(ref, scope="profiles"))
    with pytest.raises(QueryError, match="profile_requires_scalar_projection"):
        render(agent, graph, draft)
    assert graph.result(ref, scope="profiles") == source


def test_next_and_view_switch_keep_mount_rows_after_source_scope_is_released(profile_runtime):
    agent, _, _, graph = profile_runtime
    data = rows()
    draft, _ = mount_draft(agent, graph, data)
    reply = pending(render(agent, graph, draft))
    graph.release("profiles")
    delivered = []
    for expected_index in (0, 2, 1):
        start = reply.position
        pages = reply.pages(1)
        table = blocks(pages, "table")[0]
        assert [cell["text"] for cell in table["cells"][0]] == ["Server", "Remote path", "Local mount"]
        actual = [cell["text"] for cell in table["cells"][1]]
        assert actual == [data[expected_index][key] for key in ("server", "remote", "local")]
        delivered.append(actual[2])
        # Delivery commits this range only after all its messages are sent.
        reply.last_page_start = start
        reply.position = pages[-1].end
        position = reply.position
        assert reply.switch_view("blocks")
        assert data[expected_index]["local"] in "\n".join(page.text for page in reply.view_fragments)
        assert reply.position == position
        reply.view_fragments.clear()
        assert reply.switch_view("table")
        assert blocks(reply.view_fragments, "table")[0]["cells"][1][-1]["text"] == actual[-1]
        assert reply.position == position
        reply.view_fragments.clear()
    assert reply.remaining == 0 and reply.shown == 3 and len(set(delivered)) == 3


@pytest.mark.asyncio
async def test_mount_guide_queries_full_scalar_rows_instead_of_collecting_paths(profile_runtime):
    agent, _, _, graph = profile_runtime
    hosts = list(agent.topology2.snapshot.hosts.values())
    data = rows()
    clients = {"rack-B": hosts[0], "rack-A": hosts[1]}
    for row in data:
        host = clients[row["client"]]
        mount = from_mapping(type(host.storage), {"mounts": {row["local"]: {
            "kind": "nfs", "source": row["server"] + ":" + row["remote"], "source_path": row["remote"],
        }}})
        host.storage.mounts.update(mount.mounts)
    reindex(agent.topology2.snapshot)
    guide = agent.settings.e0_declaration.query_guides["nfs_mount_query_patterns"]
    query = guide.split("\n\n", 1)[0]
    preview = await agent.infrastructure_service.query(query, scope="mount-guide")
    ref = preview["result_ref"]
    retained = deepcopy(graph.result(ref, scope="mount-guide"))
    assert len(retained["rows"]) == 3
    assert all(isinstance(value, str) for row in retained["rows"] for value in row.values())
    assert {row["local_mount"] for row in retained["rows"]} == {row["local"] for row in data}
    draft = agent.standard.answer_model.model_validate({"presentation": {"kind": "table", "result_refs": [ref],
        "result_profiles": {ref: {"profile": "nfs_mounts", "bindings": {
            "client": "client", "server": "server", "remote_path": "remote_path", "local_mount": "local_mount",
        }}}}})
    wire = agent.standard.encode_answer_transport(draft.model_dump())
    answer = render_answer(agent.standard.decode_answer_transport(wire), graph, scope="mount-guide",
        settings=agent.settings.e0.presentation, declaration=agent.settings.e0_declaration)
    pages = pending(answer).pages(None)
    assert sum(len(table["cells"]) - 1 for table in blocks(pages, "table")) == 3
    assert all([cell["text"] for cell in table["cells"][0]] == ["Server", "Remote path", "Local mount"]
               for table in blocks(pages, "table"))
    assert graph.result(ref, scope="mount-guide") == retained


def test_long_path_fitting_the_message_budget_stays_in_one_native_row():
    path = "/" + "/".join("retained-component" for _ in range(100))
    row = ["storage.example.internal", "/exports/data", path]
    pages = table_pages(["Server", "Remote path", "Local mount"], [row], chunk_size=3400)
    tables = [block for _, rich in pages for block in rich["blocks"] if block["type"] == "table"]
    assert len(tables) == 1 and len(tables[0]["cells"]) == 2
    assert [cell["text"] for cell in tables[0]["cells"][1]] == row


def test_path_exceeding_transport_budget_keeps_every_character():
    path = "/" + "/".join("retained-component" for _ in range(700))
    pages = table_pages(["Server", "Remote path", "Local mount"],
        [["storage.example.internal", "/exports/data", path]], chunk_size=3400)
    tables = [block for _, rich in pages for block in rich["blocks"] if block["type"] == "table"]
    assert "".join(row[2]["text"] for table in tables for row in table["cells"][1:]) == path
    assert all([cell["text"] for cell in table["cells"][0]] == ["Server", "Remote path", "Local mount"]
               for table in tables)
