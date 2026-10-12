"""Regression coverage for the actual Telegram examples: useful state, no repetitive green cards."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nerdush.agent.presentation import (
    render_answer,
)
from nerdush.agent.topology2_actions import Topology2Actions
from nerdush.message_formats import default_message_formats
from nerdush.telegram.formatting import markdown_to_telegram_html
from nerdush.telegram.handlers import _reply_chunks
from nerdush.telegram.paging import PendingReply


def reply(text, page_rows=10, *, formats=None):
    return PendingReply.parse(
        text, chunk_size=1000, page_rows=page_rows, width_chars=80, formats=formats
    )


def test_model_authored_problem_table_has_no_service_column_or_text_state():
    text = "| State | Host | Service | Details |\n|---|---|---|---|\n| CRIT | node2 | HTTPS Airflow | HTTP 502 Bad Gateway |\n| WARN | node3 | Filesystem / | Used 87% |"
    pending = reply(text)
    rendered = "\n".join(p.text for p in pending.pages(None))
    assert "> 🔴 **node2**" in rendered and "> 🟡 **node3**" in rendered
    assert "HTTP 502 Bad Gateway" in rendered and "Used 87%" in rendered
    assert "Service" not in rendered and "HTTPS Airflow" not in rendered
    assert "CRIT" not in rendered and "WARN" not in rendered and "```" not in rendered
    assert " · —" not in rendered


async def test_raw_model_table_is_formatted_at_actual_telegram_send_boundary():
    message = SimpleNamespace(reply_text=AsyncMock())
    await _reply_chunks(
        SimpleNamespace(effective_message=message),
        "| State | Host | Service | Details |\n|---|---|---|---|\n| CRIT | node2 | Airflow | HTTP 502 |",
        1000,
    )
    sent = "\n".join(call.args[0] for call in message.reply_text.await_args_list)
    assert "<blockquote>" in sent and "🔴" in sent and "HTTP 502" in sent
    assert "Airflow" not in sent and "CRIT" not in sent


def test_healthy_checks_use_one_neutral_table_without_green_icons():
    text = "| State | Host | Service | Age | Details |\n|---|---|---|---|---|\n| OK | LabPC | Memory | — | RAM used 18% |\n| OK | LabPC | Uptime | — | Up 14 days |\n| OK | LabPC | Time | — | Found 1 peer |"
    pending = reply(text)
    pages = pending.pages(None)
    rendered = "\n".join(p.text for p in pages)
    html = "\n".join(markdown_to_telegram_html(p.text) for p in pages)
    assert "OK checks shown: 3" in rendered and rendered.count("LabPC") == 1
    assert "Memory" in rendered and "Uptime" in rendered and "Time" in rendered
    assert "RAM used 18%" in rendered and "Found 1 peer" in rendered
    assert "🟢" not in rendered and "<blockquote>" not in html
    assert "Age" not in rendered and "```text" in rendered


def test_mixed_problems_and_healthy_checks_keep_source_order_and_exact_paging():
    text = "| Status | Host | Service | Details |\n|---|---|---|---|\n| WARN | LabPC | Filesystem C:/ | Used 87% |\n| OK | LabPC | Memory | RAM used 18% |\n| OK | LabPC | Time | Found 1 peer |"
    pending = reply(text, page_rows=2)
    first = pending.pages(2)
    text = "\n".join(p.text for p in first)
    assert text.index("Used 87%") < text.index("Memory")
    assert "Filesystem" not in text and "🟡" in text and "🟢" not in text
    assert "Time" not in text
    pending.position = first[-1].end
    assert (pending.total, pending.shown, pending.remaining) == (3, 2, 1)
    assert "Found 1 peer" in "\n".join(p.text for p in pending.pages(None))


def test_localized_headers_and_numeric_service_states_follow_same_policy():
    text = "| Статус | Хост | Сервис | Подробности |\n|---|---|---|---|\n| 2 | node2 | Disk | Полный текст |\n| 1 | node3 | Memory | Предупреждение |"
    output = "\n".join(p.text for p in reply(text).pages(None))
    assert "> 🔴 **node2**" in output and "> 🟡 **node3**" in output
    assert "Полный текст" in output and "Сервис" not in output


def test_literal_code_block_is_not_treated_as_a_monitoring_table():
    text = "```text\n| State | Host | Service | Details |\n|---|---|---|---|\n| CRIT | x | y | z |\n```"
    pending = reply(text)
    assert not pending.tabular and pending.pages(None)[0].text == text


def test_valid_markdown_without_outer_pipes_uses_same_formatting():
    text = "State | Host | Service | Details\n--- | --- | --- | ---\nCRIT | node2 | Airflow | HTTP 502"
    pending = reply(text)
    output = pending.pages(None)[0].text
    assert pending.tabular and "> 🔴 **node2**" in output
    assert "HTTP 502" in output and "Airflow" not in output


async def test_host_reachability_returns_one_state_without_hardware_query():
    from nerdush.config import PresentationSettings

    rows = [
        {
            "name": "node2",
            "state": 0,
            "plugin_output": "192.168.22.162 rta 0.078ms lost 0%",
        }
    ]
    repository = SimpleNamespace(
        resolve_host_identity=AsyncMock(
            return_value={"status": "verified", "canonical_name": "node2"}
        )
    )
    query = AsyncMock(
        side_effect=AssertionError("No hardware inventory for reachability")
    )
    live = AsyncMock(return_value={"result_ref": "live", "query_complete": True})
    draft = await Topology2Actions(repository, query, live=live).execute(
        [{"action_id": "host_status", "slots": {"host": "node2"}}], language="en"
    )
    service = SimpleNamespace(
        result=lambda ref, scope: {"rows": rows, "query_complete": True}
    )
    rendered = render_answer(
        draft, service, scope="turn", settings=PresentationSettings()
    )
    output = "\n".join(p.text for p in reply(rendered).pages(None))
    assert output.startswith("> 🟢 **node2**") and "0.078ms" in output
    assert "RAM" not in output and "CPU" not in output and "not reported" not in output
    query.assert_not_awaited()
    live.assert_awaited_once()


def test_explicit_grid_override_is_available_in_yaml_policy():
    policy = default_message_formats()
    policy.table_rendering.layout = "grid"
    policy.monitoring.layout = "grid"
    pending = PendingReply.parse(
        "| Host | RAM |\n|---|---|\n| node2 | 384 GiB |",
        chunk_size=1000,
        page_rows=10,
        width_chars=80,
        formats=policy,
    )
    assert "```text" in pending.pages(None)[0].text


def test_duplicate_columns_are_compared_across_the_whole_selection():
    text = "| Interface | Name | Other |\n|---|---|---|\n| eno1 | eno1 | eno1 |\n| eno2 | eno2 | different |"
    pending = reply(text, page_rows=1)
    assert pending.units[0].headers == ["Interface / Name", "Other"]
    assert pending.total == 2
    first = pending.pages(1)
    assert "Other" in first[0].text
    pending.position = first[-1].end
    assert "different" in pending.pages(None)[0].text


def test_missing_values_and_different_units_do_not_become_duplicate_facts():
    text = "| Bytes | Count | Absent A | Absent B |\n|---|---|---|---|\n| 1 GiB | 1 | — | — |\n| 2 GiB | 2 | — | — |"
    pending = reply(text)
    assert pending.units[0].headers == ["Bytes", "Count", "Absent A", "Absent B"]


def test_yml_can_disable_column_deduplication():
    policy = default_message_formats()
    policy.table_rendering.deduplicate_columns = False
    pending = PendingReply.parse(
        "| Interface | Name |\n|---|---|\n| eno1 | eno1 |",
        chunk_size=1000,
        page_rows=10,
        width_chars=80,
        formats=policy,
    )
    assert pending.units[0].headers == ["Interface", "Name"]


def test_host_context_is_decided_before_pagination():
    pending = reply(
        "| Host | Interface |\n|---|---|\n| node2 | eno1 |\n| node3 | eno2 |",
        page_rows=1,
    )
    assert all(unit.shared_host is None for unit in pending.units)
    assert "Host" in pending.pages(1)[0].text


def test_constant_properties_use_context_without_collapsing_identical_rows():
    formats = default_message_formats().model_copy(deep=True)
    formats.table_rendering.model_tables_contextual_constants = True
    pending = reply(
        "| Interface | Kind | Speed |\n|---|---|---|\n| eno1 | physical | 10000 |\n| eno1 | physical | 10000 |",
        page_rows=1,
        formats=formats,
    )
    output = pending.pages(1)[0].text
    assert "**Kind**: physical" in output and "**Speed**: 10000" in output
    assert "Interface" in output and "eno1" in output and pending.total == 2


def test_context_constants_are_not_inferred_from_one_page():
    pending = reply(
        "| Interface | Speed |\n|---|---|\n| eno1 | 10000 |\n| eno2 | 1000 |",
        page_rows=1,
    )
    assert pending.units[0].shared_fields == []
    assert "Speed" in pending.pages(1)[0].text


def test_constant_missing_neighbor_is_one_note_above_the_table():
    formats = default_message_formats().model_copy(deep=True)
    formats.table_rendering.model_tables_contextual_constants = True
    pending = reply(
        "| Host | Interface | Recorded LLDP neighbor |\n|---|---|---|\n| node2 | eno1 | not reported |\n| node3 | eno2 | not reported |",
        formats=formats,
    )
    output = pending.pages(None)[0].text
    assert output.count("Not populated in any row: Recorded LLDP neighbor") == 1
    assert "```text" in output and "> **" not in output
    assert "Host" in output and "Interface" in output and pending.total == 2


def test_nested_interface_selection_is_a_deduplicated_neutral_table():
    from nerdush.config import PresentationSettings

    rows = [
        {
            "host": "node2",
            "interface": name,
            "name": name,
            "kind": "physical",
            "speed_mbps": 10000,
            "addresses": {f"192.168.75.{number}": {"prefix": 22, "dns_names": []}},
        }
        for number, name in enumerate(["eno1", "eno2"], 162)
    ]
    before = deepcopy(rows)
    service = SimpleNamespace(
        result=lambda ref, scope: {"rows": rows, "query_complete": True}
    )
    from nerdush.agent.presentation import AnswerContent, AnswerDraft, Presentation

    text = render_answer(
        AnswerDraft(
            content=AnswerContent(),
            presentation=Presentation(
                kind="table", purpose="list", result_refs=["result"]
            ),
        ),
        service,
        scope="turn",
        settings=PresentationSettings(),
    )
    pending = reply(text)
    assert pending.tabular and len(pending.units[0].headers) == 5
    assert pending.units[0].headers[1] == "interface / name"
    pages = pending.pages(None)
    rendered = "\n".join(page.text for page in pages)
    assert rendered.count("node2") == 1 and "eno1" in rendered and "eno2" in rendered
    assert "192.168.75.162" in rendered and "192.168.75.163" in rendered
    assert "```text" in rendered and "<blockquote>" not in markdown_to_telegram_html(
        rendered
    )
    assert (pending.total, rows) == (2, before)
