"""Exercise declared monitoring views through the scripted model cycle and buttons."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import ToolMessage

from nerdush.presentation.answer import render_answer
from nerdush.telegram.handlers import _deliver_reply, reply_page_callback
from test_agent_service import ScriptedModel
from test_agent_service import runtime as runtime  # noqa: PLC0414
from test_telegram_paging import environment


class MonitoringModel(ScriptedModel):
    """Declare row views, evidence-only references or prose without semantic repair."""

    mode: str = "selection_fact"
    preserve_columns: bool = False

    def _final_message(self, draft):
        ref = draft["presentation"]["result_refs"][0]
        if self.mode == "unreferenced":
            draft = {"content": {"paragraphs": ["Only the most urgent issues are mentioned."]}}
        else:
            draft = {
                "content": {"paragraphs": ["Monitoring problems."], "facts": [
                    {"result_ref": ref, "key": "facts.selected_rows", "label": "Active problem records"}]},
                "presentation": {"kind": "table" if self.mode == "records" else "text",
                                 "purpose": "diagnosis", "include_rows": self.mode == "records",
                                 "preserve_columns": self.preserve_columns,
                                 "result_refs": [ref] if self.mode in {"hidden_rows", "records"} else []},
            }
        return super()._final_message(draft)


@pytest.mark.parametrize("mode", ["records", "selection_fact", "hidden_rows", "unreferenced"])
@pytest.mark.parametrize("preserve_columns", [False, True])
@pytest.mark.parametrize("user_text", ["Check for the problems in our company", "Проверь состояние мониторинга"])
@pytest.mark.parametrize("projection", ["row", "row AS records", "row.host AS host, row.service AS service, "
    "row.state AS state, row.output AS output, row.last_state_change AS last_state_change, row.kind AS kind"])
async def test_monitoring_delivery_honors_declared_rows_without_losing_retained_evidence(runtime, mode, user_text, projection, preserve_columns, monkeypatch):
    agent, _, sessions, service = runtime
    changed = datetime.now(UTC).timestamp() - 20 * 86400
    rows = [{"host_name": f"host-{index:02d}", "description": "hidden-service-name",
             "state": 2 if index < 4 else 1, "plugin_output": f"Complete detail {index:02d}",
             "last_state_change": changed, "last_check": datetime.now(UTC).timestamp()}
            for index in range(23)]

    async def read(name, **kwargs):
        return rows if name.endswith("services") else []

    reader = AsyncMock(side_effect=read)
    monkeypatch.setattr(type(agent.topology2.reader), "run", reader)
    agent.infrastructure_service.live = SimpleNamespace()
    agent.infrastructure_service.enabled = lambda name: True
    model = MonitoringModel(query=True, mode=mode, preserve_columns=preserve_columns, query_plan={"query":
        "CALL infrastructure.problems({severity:'all', actionable:false}) YIELD row RETURN " + projection})
    agent.models.instance = model
    agent._agents.clear()
    answer = await agent.respond("monitoring:cards", user_text, request_id="monitoring-cards")
    assert answer.delivery == "page"
    assert len(model._seen) == 2
    assert reader.await_count == 2  # one filtered services/hosts acquisition
    payload = json.loads(next(message.content for message in model._seen[1]
                             if isinstance(message, ToolMessage) and message.name == "query_infrastructure"))
    assert payload["preview"]["returned_rows"] == 1 and payload["preview"]["total_rows"] == 23
    assert sessions.append_turn.await_args.args[2] == answer
    assert not service.results and not service.active_scopes
    archive = await agent.selection_archive.load("monitoring:cards")
    if mode == "unreferenced":
        assert answer == "Only the most urgent issues are mentioned."
        assert not answer.result_refs and not archive
    else:
        # Citing a fact or hiding rows preserves the complete source selection
        # for follow-ups without automatically turning it into a record table.
        saved = archive["results"][answer.result_refs[0]]
        assert len(saved["rows"]) == 23
    if mode != "records":
        assert not answer.tables
        assert all(row["plugin_output"] not in answer for row in rows)
        return
    assert sum(table.rows for table in answer.tables) == 23
    assert all(row["plugin_output"] in answer for row in rows)

    message, update, context, container, runtime_state = environment()
    message.text = user_text
    assert not await _deliver_reply(update, context=context, container=container, text=answer)
    pending = runtime_state.pending_reply("telegram:123:0:456")
    assert (pending.total, pending.shown, pending.remaining) == (23, 10, 13)
    sent = "\n".join(call.args[0] for call in message.reply_text.await_args_list)
    assert "<blockquote>" not in sent and "<pre><code>" in sent
    assert "🔴" in sent and "🟡" in sent and "host-00" in sent and "20d" in sent
    assert "Complete detail 09" in sent and "Complete detail 10" not in sent
    assert "hidden-service-name" in sent
    buttons = message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0]
    assert len(buttons) == 3 and buttons[2].callback_data.endswith(":blocks")

    # Switch the current row range before continuing it. Both representations
    # keep the selected service field after the infrastructure scope is released.
    query = SimpleNamespace(data=buttons[2].callback_data, answer=AsyncMock(),
                            edit_message_reply_markup=AsyncMock(), message=message)
    update.callback_query = query
    message.reply_text.reset_mock()
    await reply_page_callback(update, context)
    sent = "\n".join(call.args[0] for call in message.reply_text.await_args_list)
    assert "<blockquote>" not in sent and "<pre>" not in sent
    assert "<b>host-00</b>" in sent and "20d" in sent
    assert "hidden-service-name" in sent and "Complete detail 09" in sent
    assert "Complete detail 10" not in sent and pending.shown == 10
    assert pending.view_mode == "blocks"

    buttons = message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0]
    query.data = buttons[0].callback_data
    message.reply_text.reset_mock()
    await reply_page_callback(update, context)
    assert (pending.shown, pending.remaining) == (20, 3)
    sent = "\n".join(call.args[0] for call in message.reply_text.await_args_list)
    assert "<pre>" not in sent and "<blockquote>" not in sent
    assert "Complete detail 10" in sent and "Complete detail 19" in sent
    assert "Complete detail 20" not in sent and "hidden-service-name" in sent

    buttons = message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0]
    query.data = buttons[2].callback_data
    message.reply_text.reset_mock()
    await reply_page_callback(update, context)
    sent = "\n".join(call.args[0] for call in message.reply_text.await_args_list)
    assert "<pre><code>" in sent and "Complete detail 10" in sent
    assert "Complete detail 19" in sent and "Complete detail 20" not in sent
    assert pending.shown == 20 and pending.view_mode == "table"

    buttons = message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0]
    query.data = buttons[1].callback_data
    message.reply_text.reset_mock()
    await reply_page_callback(update, context)
    sent = "\n".join(call.args[0] for call in message.reply_text.await_args_list)
    assert "<pre><code>" in sent and "Complete detail 22" in sent and pending.complete
    assert runtime_state.pending_reply("telegram:123:0:456") is pending
    buttons = message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0]
    assert len(buttons) == 1 and buttons[0].callback_data.endswith(":blocks")
    assert reader.await_count == 2
    container.agent.respond.assert_not_awaited()


@pytest.mark.parametrize("other_column", [False, True])
def test_record_card_detection_preserves_heterogeneous_or_extra_projections(runtime, other_column):
    agent, _, _, service = runtime
    service.begin_scope("record-columns")
    records = [{"row": {"label": "AnyProcedureRecord", "key": 0,
        "properties": {"host": "one", "state": "CRIT", "output": "Full detail"}}},
        {"row": {"label": "AnyProcedureRecord", "key": 1,
        "properties": {"host": "two", "state": "WARN", "output": "Other detail"}}}]
    if other_column:
        for record in records:
            record["evidence"] = "Additional projected evidence"
    else:
        records[1]["row"]["properties"] = {"inventory": "Different record"}
    payload = service.retain_report({"rows": records, "query_complete": True}, scope="record-columns")
    draft = agent.standard.normalize_answer({"presentation": {"kind": "table", "preserve_columns": True,
        "result_refs": [payload["result_ref"]]}})
    answer = render_answer(draft, service, scope="record-columns", settings=agent.settings.e0.presentation,
                           declaration=agent.settings.e0_declaration)
    assert "Full detail" in answer and "🔴" not in answer
    assert ("Additional projected evidence" if other_column else "Different record") in answer
    assert sum(table.rows for table in answer.tables) == 2
    assert service.result(payload["result_ref"], scope="record-columns")["rows"] == records
    service.release("record-columns")


@pytest.mark.parametrize("selected_summary", [False, True])
def test_hidden_record_view_respects_explicit_summary_selection(runtime, selected_summary):
    """Rows stay hidden; an explicitly selected summary may still render a table."""
    agent, _, _, service = runtime
    service.begin_scope("selection-view")
    payload = service.retain_report({"rows": [{"evidence": "Complete record evidence"}],
        "summaries": {"totals": [{"inputs": 1}]}, "query_complete": True}, scope="selection-view")
    draft = agent.standard.normalize_answer({"content": {"facts": [
        {"result_ref": payload["result_ref"], "key": "facts.selected_rows", "label": "Records"}]},
        "presentation": {"include_rows": False, "summary_columns": {"totals": []} if selected_summary else {}}})
    answer = render_answer(draft, service, scope="selection-view", settings=agent.settings.e0.presentation,
                           declaration=agent.settings.e0_declaration)
    assert "Complete record evidence" not in answer
    assert sum(table.rows for table in answer.tables) == (1 if selected_summary else 0)
    assert "**Records**: 1" in answer
    service.release("selection-view")


async def test_queried_scalar_count_does_not_add_a_redundant_table(runtime):
    agent, _, _, service = runtime
    service.begin_scope("scalar-count")
    payload = await agent.infrastructure_service.query("MATCH (h:Host) RETURN count(h) AS hosts", scope="scalar-count")
    draft = agent.standard.normalize_answer({"content": {"facts": [
        {"result_ref": payload["result_ref"], "key": "rows.0.hosts", "label": "Hosts"}]}})
    answer = render_answer(draft, service, scope="scalar-count", settings=agent.settings.e0.presentation,
                           declaration=agent.settings.e0_declaration)
    assert "**Hosts**: 3" in answer and not answer.tables
    service.release("scalar-count")


def test_monitoring_layout_preserves_additional_selected_measurements(runtime):
    agent, _, _, service = runtime
    service.begin_scope("extra-measurement")
    result = service.retain_report({"rows": [{"host": "one", "state": "CRIT", "output": "Full details", "measurement": 12345}],
        "query_complete": True}, scope="extra-measurement")
    draft = agent.standard.normalize_answer({"presentation": {"kind": "table", "preserve_columns": True,
        "result_refs": [result["result_ref"]]}})
    answer = render_answer(draft, service, scope="extra-measurement", settings=agent.settings.e0.presentation,
        declaration=agent.settings.e0_declaration)
    assert "12345" in answer and "Full details" in answer
    assert "measurement" in answer
    service.release("extra-measurement")
